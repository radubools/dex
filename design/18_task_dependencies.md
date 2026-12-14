# 18 · Task dependencies and the task graph

Module: `src/dex/deps.py` (`Dependencies`), with `DepStore` in `store.py`, the
agent's tools in `runner.py` (`_task_tools`) and the view in
`web/src/components/TaskGraph.tsx`.

## Why

A game's assets and its stories depend on each other. How much a lesson can
show is limited by the models, props and sounds the game has; a chat in the
game is asked for a change that belongs to an asset made in another thread.
Before this, a task could only work inside its own package. Anything it
needed from elsewhere had to wait for a person to start it by hand, and the
task meanwhile either worked round the gap or finished without it.

Now a task can start or continue the work it needs, in the thread where that
work belongs, and wait for it. Every such link is an edge in a DAG of tasks,
and the **Task graph** view shows the live part of it.

## The tools

Every task except a survey gets them, in the in-process `dex` MCP server
beside `ask_user`:

| Tool | Does |
|---|---|
| `project_threads` | Lists the project's threads (asset work has one per kind of asset). |
| `find_tasks(query, thread?)` | Finds existing tasks by words in title, slug, package or brief: one entry per package, its latest attempt. |
| `start_task(title, brief, slug, skill?, thread?)` | Starts a new task in the thread of the skill that makes it (design/26), or an existing thread named, of the same project. The thread records who asked. |
| `continue_task(task, message)` | Asks an existing task for a change: a follow-up note to its latest attempt (`queue_message`). A run under way takes it at its next step (below); otherwise it becomes a new attempt in the same package. |
| `task_status(tasks?)` | Where tasks stand now: state, done, package directory, summary or error. |
| `wait_for_tasks(tasks?)` | Parks the task as **blocked** (below) unless they are all done. It never waits in the turn: a waiting run would hold the slot the tasks it waits on need. |

`start_task` and `continue_task` record an edge: the task **depends on** the
one it started or continued. `wait_for_tasks` records one for every task it
waits on. The tools' own descriptions tell the agent to be judicious: look
first, continue rather than duplicate, write a brief that stands on its own,
and remember that every task spends the operator's usage. The game-story
skill and the ML project's guide say when a story should and should not ask
for an asset.

Refused, with the reason returned to the agent:

- **a cycle**: depending on a task that already waits for this one, directly
  or through others, or on its own package;
- **too deep**: a task `MAX_DEPTH` (3) levels below a waiter may not start more;
- **too many**: one task may start or continue at most `MAX_DEPS` (50);
- another project, an unknown thread, a skill with no thread, an empty brief.

The three graph checks count over whole chains, not single attempts: the
attempts of one package share its edges, its depth and what waits above it,
so a follow-up neither resets the limits nor slips a cycle past the guard.

### Asset work always goes to its own task, in its own thread

- **A chat never makes or edits an asset or a story.** Its brief says so, and
  the permission policy enforces it (`PermissionPolicy(delegate_assets=True)`
  for chat tasks): it refuses package files in the chat's own directory
  (`manifest.json`, `story.json`, `e2e.json`, models, sounds), any write into
  the game's installed assets, and shell commands that build, copy or install
  a package, except the game's own puller. The chat changes an existing one
  with `continue_task` (its task lives in its thread) or starts a new one with
  `start_task`.
- **`start_task` picks the right thread.** It needs a slug with its type
  prefix (`dataviz-`, `story-`, …), and refuses a thread other than the one
  most packages of that prefix were made in (`Dependencies.home_thread`,
  when there are at least two). A prefix with no home yet may go anywhere.

### A new set of lessons: the catalog first

A game's lessons are listed in its story catalog (kind `catalog`, the
`game-catalog` skill, in the project's Catalog thread). A chat or story task
asked for a new set of lessons first continues (or starts) the catalog task
with the new section or tiles as placeholders and waits for it; the chat
pulls it, so the game shows the set as coming soon; only then does it start
one story task per lesson, each naming its `story/<name>` from the catalog.
The chat brief, the game-story skill and the project brief all say so; a
tile goes live in the game when its story is pulled, with no second catalog
change. A chat may not write `catalog.json` itself (`PACKAGE_FILES`).

## Done follows the chain

An edge points at the attempt it was made to, but attempts chain (`parent_id`)
and a follow-up continues the same package. So a dependency's state is its
**latest attempt's**, and it is **done** when that attempt has ended
(succeeded, failed, cancelled or archived) and no follow-up note is still
queued for it. A note queued on a running task keeps it not-done until the
attempt that note starts has finished too.

## Blocked: waiting without holding anything

```mermaid
sequenceDiagram
  participant P as Parent task (story)
  participant D as dex (deps.py)
  participant C as Child task (asset thread)
  P->>D: start_task(thread, brief)
  D->>C: submit, edge P → C, note in C's thread
  P->>D: wait_for_tasks()
  D-->>P: not done: parked, end your turn
  P->>D: turn ends → state blocked, waiting_on [C]
  Note over P: no worker slot, no timeout
  C->>C: runs, succeeds or fails
  D->>D: waker (every 3 s): all done?
  D->>P: queued, priority 1, wake_note
  P->>P: claimed first, same session resumed with the note
```

- **A task is not done before what it asked for is.** When a turn ends while
  anything the task started, continued or waits on is not done, the run is
  recorded **blocked** instead of judged, whether or not it called
  `wait_for_tasks` (which only parks it sooner, telling it to end its turn).
  Skill promotion waits, and the empty-package rule is applied to both halves:
  a woken run that only reviews passes if the run before it wrote the package
  (its `blocked` event records `wrote`).
- **Chats and design turns too.** Their last message before blocking tells the
  person what they wait for; woken, they check the result, finish, and say
  so. A game chat finishes by pulling exactly the packages it asked for into
  its game with the game's own puller (`pull_dex_assets.py <game> --only
  <task-dir>`, from `game_chat.pull_command`), so they get the game's checks
  (validation, a story's passing in-game test) and nothing else that happens
  to be ready comes along. A message the person sends while one
  is blocked resumes it at once (below).
- A blocked task holds **no worker slot** and **no timeout runs**: its run
  ended. The next run, after waking, gets the full `task_timeout_s` again.
  This is what keeps the queue from deadlocking: with six slots, six parents
  each blocking in-turn would leave no slot for the children they wait on.
- Its working copies of skills (doc 17) are kept, and reused on resume when
  the skill version has not moved.
- Shown with an orange dot (dex) and 🟠 *Waiting on other tasks* (a game's chat panel).
- The **waker** checks blocked tasks every `WAKE_EVERY_S` (3 s). When all a
  task waits on are done, it is queued with `priority` 1, `resumed_from` its
  session, and a `wake_note` listing each dependency: state, summary or
  error, package directory. `claim` orders by priority first, so a woken
  task goes before all other queued work; claiming resets the priority.
- What a blocked task waits on runs **ahead of the queue**: when it parks,
  and on every waker pass while it stays blocked, the latest attempt of each
  package it waits on is raised one level above the waiter, and at least to
  1 (`raise_dependencies`). Deeper work goes first: a chat waiting on forty
  stories raises them to 1, and a story waiting on its captions raises those
  to 2, ahead of the stories still queued. Each waker pass carries it one
  level further down a chain. The pass covers a follow-up attempt that
  a `continue_task` note starts when its target is not running.
- **A note reaches a running target at its next step.** `queue_message`
  flags the live task (`notes_waiting`) instead of holding the note for the
  run's end. The target's next tool call is refused with the note in its
  place (`note_between_steps`; the agent repeats the call if it still needs
  it), or, when the turn ends before any call, the note is sent as the next
  turn of the same session. Nothing is cut short mid-step, unlike a person's
  message (`say`), which interrupts the turn under way. The note's run
  options (e2e off) apply from then on. A note for a **blocked** task
  resumes it now (`wake_for_note`), in its session and first in line, told
  what it still waits on; it acts on the note and blocks again until they
  are done. So does a note that arrived after a run's last step when that
  run ended blocked. A queued task takes its notes when it starts, and a
  finished one gets them as its next attempt.
- The resumed session is sent only the note (it already has the brief). If the
  session cannot be resumed, the fresh one gets the brief and the note.
- A failed or cancelled dependency still wakes its waiter: the note says so,
  and the waiter decides (a `continue_task`, or a way round it).

```mermaid
stateDiagram-v2
  running --> blocked: turn ends, something it<br/>started or continued not done
  blocked --> queued: every dependency done (priority 1)
  queued --> running: claimed first
  blocked --> cancelled: Stop
```

## Prioritize: to the front, with everything under it

A task waiting to run (queued, paused or blocked) can be moved to the front:
the task panel's **⇡ Prioritize** (`POST /api/tasks/{id}/prioritize`,
`Dependencies.prioritize`). It raises the task, and **every task under it in
the graph** (what it started, continued or waits on, and theirs, all the way
down; an edge held by any attempt of a package counts, and the package's
latest attempt is the one raised), to priority 2. The claim order is
`priority`, then work that has run before, then `seq`, so the next free slot
takes them before everything else; paused work is put back in the same order.
Nothing running is stopped.

| priority | means |
|---|---|
| 0 | ordinary queued work |
| 1+ | woken: what it waited on is done; or waited on by a blocked task, one above it (above) |
| 2 | prioritized by the operator, with everything under it |

A claim resets it to 0. A prioritized task that blocks keeps its 2 when it
wakes, so it goes before other woken work. The panel shows ⇡ next on a
prioritized task until it starts. Only the order changes: creation times and
`seq` stay as they were, so the threads still read in the order things were
asked.

## Run options pass down

A task carries `options`, set by whoever started it; today one, `e2e`. A game
chat sets it from its panel's **E2E tests** switch (`context.e2e`). With
`{"e2e": false}` the runner appends a note to the brief (skip end-to-end
tests and their reports; every other check stays) and sets `DEX_SKIP_E2E=1`
in the agent's environment, and a game chat pulls with `--allow-untested`.

The options pass down the graph: `start_task` gives the new task the
waiter's (`deps.INHERITED`), and `continue_task` queues its note with them,
so the attempt that note starts runs the same way (`task_messages.options`,
merged by `deliver_messages`). A message a player sends to a running chat
updates that chat's options for what it starts from then on.

## The task graph view

`GET /api/dag?project=` returns the active part of the graph. A node is a task
**chain** (all attempts of one package) drawn as its latest attempt. Shown:

- every chain that is queued, running, awaiting input, paused or blocked,
  whether or not it has edges (isolated nodes are fine);
- finished chains joined by an edge to an active one;
- finished chains that took part in an edge and ended in the last 6 hours.

It is one of the main views, beside Chat, Review feed and Library (🕸 in the
header's view toggle, `?view=graph` in the URL): it fills the main column, and
clicking a task opens its run in the task panel beside it, as a step back
returns from, with the graph still on screen, the open task outlined and the
drawing refitted to the narrower column. It refetches when the event stream reports
a change to the graph (`task_created`, `task_state`, `task_dependency`,
`task_message_delivered`; several close together make one fetch), and every
half minute in case the stream is down. dagre lays out each group of connected
tasks and the boxes are plain HTML. Mermaid took about a second to draw 213 nodes
and froze the page while it did; this takes a few tens of milliseconds, and the
app's re-renders (one per streamed event) leave it alone. Groups run left to right: the
task that asked (a chat, say) on the left, an edge running right from it to
each task it waits on. More than ten children that wait on nothing else are one
framed block, in columns of at most ten, newest at the top, with one arrow to it: to
dagre the block is one big node, because links to hold a grid took ten times as long.
Groups stack newest first, by when their asking task
last started, so they keep their place while their tasks move. Tasks with no
dependencies share one column at the end, newest at the top. Every diagram
is drawn at one scale, the one that fits the widest, down to 0.6: past that it scrolls sideways. Nodes are coloured by
state, and each names its thread. Clicking a node opens the task beside the graph.
A status dropdown above the diagrams narrows them to the tasks in any number of
states, with each request that started one, and only the arrows between what is left.

## Improvement opportunities

- **The planner cannot route tasks to other threads.** A plan's tasks all
  land in the thread it was made in; asset tasks a planning chat proposes
  could go straight to their asset threads.
- **No budget per graph.** The limits count tasks, not dollars; a graph could
  carry a spending cap that a child's cost counts against.
- **Waking polls.** Every 3 s is cheap at this scale; a task_state event could
  wake the waiter at once instead.
- **One project only.** A game whose assets live in another project cannot
  depend on them.
- **The view is per project and redraws whole.** Fine for tens of nodes; a
  large graph would want incremental layout.
