# 31 · dex-remote

People who are not on this machine send tasks from a page on Google Cloud;
the tasks run here like any other. The cloud side, how to authorise people,
and the costs are in [`remote/README.md`](../remote/README.md). This page is
the local half, `src/dex/remote.py`.

## The switch

`remote:<slug>` in `settings`, set from Settings → *Take tasks from dex-remote
for `<project>`*. Absent means off, so every project starts off. The bridge
starts only when `~/.config/dex/remote.json` (or `DEX_REMOTE_CONFIG`) exists;
tests point that at nothing (`tests/conftest.py`).

## One tick (every 15 s)

1. Every two minutes: write `projects/<slug>` for the projects switched on
   (this machine's `machines.<name>` only), and set the Pub/Sub topic's
   publishers to the people Firestore `users/<email>` authorises. Make the
   filtered subscription of every project in Firestore `projects`, served or
   not: Pub/Sub keeps a message only for subscriptions that exist when it is
   published, so without one a request to an unserved project was dropped.
2. For each project switched on: make its filtered subscription if needed,
   pull, and handle each message:
   - `kind: task`: check the Firebase ID token in the message was valid at
     `publishTime` (Pub/Sub does not say who published), check
     `users/<email>` allows the project, resolve the attachment ids
     (SHA-256 of the bytes; `find_attachment` looks in
     `datasets/<p>/remote/attachments/<id>/`, then for any file of the
     project's data with that size and digest, and only then downloads
     `projects/<p>/attachments/<uid>/<id>` from the sender's own area and
     checks the digest; a missing or mismatched one rejects the request),
     `TaskManager.submit` into a `Remote · <email>` thread,
     record `remote_tasks`, write the request as accepted (or rejected, with
     why), ack.
   - `kind: answer`: same checks, then `TaskManager.answer` on whichever
     attempt of that task holds the question.
   - `kind: followup` (`taskId`, text, attachments): same checks,
     attachments resolved as for a task, then `TaskManager.send` on the
     chain's latest attempt, as dex's own follow-up box does: a running
     attempt takes it at its next turn, a finished one starts the next
     attempt (`parent_id`), which the mirror already follows. A
     `followup` line goes to the page's steps at once (`note_line`, numbered
     just after the latest event).
   - `kind: stop` (`taskId`): same checks, then `TaskManager.cancel` on every
     unfinished attempt of the chain, and a `stop` line on the page.
   - `kind: todo` (`taskId`, `decision` approved or rejected): same checks,
     then `Todos.decide` — the call the local Ideas view makes, which refuses
     anything that is not a proposed todo still waiting — with the sender's
     email as who decided. The outcome goes to the task document's
     `todoDecision` field (`ok`, the decision or the refusal and why, when):
     the page polls the task and sees the badge move, or why it could not.
   - An answer, follow-up, stop or decision naming a task this machine did not
     accept raises `NotHere` and is nacked: machines serving a project share
     its subscription, and Pub/Sub redelivers it to the one that has the task.
3. For each project switched on, `sweep_tasks` gives every root task of it a
   `remote_tasks` row — its own id as the `request_id`, its creator as the
   `email`, a game chat mirrored as a conversation — so every task reaches the
   page, not only the ones submitted from it. Attempts are not swept: they
   travel with their root's chain. A started task is a root here and also a
   subtask under whoever started it (step 4); the task list and the Subtasks
   tab each read what they need.
4. For each `remote_tasks` row that is not `settled`: read new events of the
   task's chain and write them as one-liners (`summarize`: state changes, one
   line per tool step — `steps.step_title`, what local Activity shows —
   questions and answers, errors, the closing summary — no prose, thinking,
   inputs or outputs); upload changed package files and list them as available
   once uploaded. Nothing is written when nothing changed, so the page's
   incremental poll costs one read. Once a task, everything under it, and its
   graph are all done and mirrored, the row is marked `settled` and the mirror
   pass skips it — a finished task costs no query per tick, whatever the age of
   the rest. A task under it going live again (a new attempt, or a resume or
   restart in place) clears the flag (`TaskStore`), so a continued task is
   mirrored again.
5. `mirror_views`, for each project switched on: the views that are not one
   task's (below), each written only when it changed. The mirror pass finishes
   with `mirror_graph_full`: every day of the graph, recomputed at most once
   an hour.

## Every task, and the project's other views

The sweep makes the first pass a backfill: rows carry the task's own
`created_at`, so the backfill works newest-first, drains each task's events
`EVENTS_PER_TICK` at a time, and uploads each package's files once (`scan_files`
caps a file at 200 MB and a package at 1,000 files). On an established project
it runs for hours — but it never gets ahead of the page: `mirror_all` takes the
request and chat rows first, every cycle, then a batch of the backfilled rows
(`BACKFILL_BATCH`), re-reading the queue between batches, so a request submitted
mid-backfill is mirrored within a batch, not when the pass ends; a row that
fails is left for the next pass. A task's state, title and file list arrive on
its first pass, its older steps fill in over the passes after.

`mirror_views` mirrors, per served project, each digest-gated in a
`remote_views:<slug>:<view>` setting:

- **The task graph, a day at a time** (`views/graph/days/<YYYY-MM-DD>`, UTC days):
  the chains with an attempt created in that day — the window the page's graph
  view asks its own server for, stepped back a day. Today's and yesterday's
  days recompute every tick (the page's windows straddle the day line), the
  days with an event since the last pass, and — at most once an hour — every
  day, for a re-run that changes an old day's node without an event in it. A
  window straddling two days merges both: a superset of the local sliding
  24-hour window.
- **The lineage** (`views/lineage`): the tasks a lineage link touches and the links
  between them, whatever their age, as `/api/lineage` builds them.
- **The library** (`views/packages`): every package in the project's assets, as
  `/api/packages` builds it — the disk walk in a thread, at most once a minute.
  A package's files are the task's mirrored files: the row carries the task
  that made it.
- **The ideas** (`views/ideas`): the list and the log's text, as `/api/ideas` builds
  them, plus each idea's small documents uploaded to the bucket the way a
  package's are — the page's idea detail reads its explanation and SPEC from
  there, from the entry's `uploads` list (`files` stays the count the library
  lists by; a list there would crash the row that renders it). Uploads are
  budgeted at 40 a pass, so a first backfill spreads out. The entries are
  **chunked** (`views/ideas/entries/<i>`, `IDEA_ENTRIES_PER_DOC` a document):
  a project's ideas with their documents can outgrow a Firestore document's
  megabyte — chinese sits at 1.1 MiB — and the write is refused whole.
- **The guide and the skills** (`views/guide`, `views/skills`, `views/skilldocs/<name>/<version>`):
  the project's AGENTS.md and the skills it has on, each with its SKILL.md —
  read-only on the page; editing stays in dex, where a skill's doc is published
  as a new version.
- **The costs** (`views/costs`, `views/costs/rows/<i>`, `views/costs/tasks/<i>`): the raw usage
  rows and the task fields the drill-down lists, chunked (Firestore caps a
  document at a megabyte; old projects have many rows). Nothing is rolled up
  here: the page's dashboard — dex's own `CostDashboard` — builds its totals,
  series, lines, coverage and slices from them, on the same windows the
  server's SQL cuts, pinned to the project on screen (its project filter is
  gone; there is nothing to narrow). Each task carries its chain's **root**:
  usage is per attempt, task documents are per root, so a re-run's row opens
  the task. The throughput sums are not mirrored, and the dashboard's rates
  degrade to none.

The task documents carry `createdBy`, `proposed` and `approval` beside the
state, so the page's idea decisions know what they may decide on.

## Table

`remote_tasks(task_id, project, request_id UNIQUE, email, last_seq,
last_state, files, done)`: `request_id` keeps a redelivered message from
queueing twice; `last_seq` is how far the events are mirrored; `files` is what
was uploaded (`path → [size, mtime_ns]`); `settled` marks a row the mirror
pass no longer polls (see above). A swept local task sits in the same table:
its `request_id` is its own id, its `email` the creator's (empty when there is
none), so the mirror treats every task alike whatever put it there.

## Viewers

The page shows files with dex's own viewers, and its six views with dex's own
components. `remote/web/vite.app.config.ts` imports `web/src/components/` —
`Viewer.tsx`, `FamilyGraph.tsx`, `KnowledgeGraph.tsx`, `TaskGraph.tsx`,
`LineageView.tsx`, `PackageLibrary.tsx`, `CostDashboard.tsx`, `Markdown.tsx`
(and what they import) into the app bundle, redirecting their `../api` and
`../assetChanges` to `remote/web/src/app/viewers/` and building their CSS from
`web/src/styles.css` (rules naming a class those files use, scoped under
`.dex-viewer`). The shim answers the views' calls from the mirrored documents
(`views/graph`, `views/lineage`, `views/packages`, `views/ideas`, `views/costs`, and the task
documents), with the shapes api.ts's own, so the components are unchanged;
the viewers' file calls are answered from the bucket. Files sit under a
made-up root `pkg/` — the shim's file map is per root now, so a package open
in the right pane (`lib/`) or an idea's documents (`idea/`) do not clobber the
open task's.
`sync_files` supplies what dex's server answers on request: a Firebase download
token per object (the URL is in the task's `files` list, readable only by
people granted the project), the widget per file (`widgets.resolve_many` on the
real asset path; the bundle uploaded once per build, remembered in the
`remote_widgets` setting), a table sidecar (`tables.read_page`, up to 5,000
rows a sheet, 8 MB) and animation info (`animation.describe`; a GIF gets no
sections and one speed, as re-timing is server-side). Mermaid loads from
jsDelivr at dex's version, because the bundle is one module imported from a
blob URL and cannot load chunks of its own. The page itself is three panes —
an always-visible side menu, the master view, and a right pane that holds the
detail of whatever is selected: a task's steps and files, a library package or
an idea's documents (with the idea's decision), a knowledge-graph entity (the
graph's own detail card, which the component draws beside itself only when the
caller does not take the selection), or the ideas log — with draggable dividers
(`web/src/split.ts`, imported as it is); a phone stacks them, the menu a strip
across the top and the right pane covering the page while something is open.
The URL is the place: `/<project>/<view>`, and under a view the item's own
segment (`/ml/task/<id>` with a subtask as `?sub=`, `/ml/library/<slug>`,
`/ml/ideas/<slug>`, `/ml/ideas/log`, `/ml/kg/<entity>`) — links are shareable,
back and forward walk them, and Hosting's rewrite serves the shell for every
path.

## Knowledge graph

A project's ontology — its constructs as entities, their relations as edges —
lives in the project's own Postgres database (the ontology skill's `kg`
schema; `src/dex/kg.py` reads it). The page draws it with the same
`KnowledgeGraph` component the local UI uses, from a mirror: each tick, for
each served project, `mirror_ontology` reads the graph and writes it to
`projects/<slug>/ontology/graph` (nodes, edges, `updatedAt`) only when its
digest changed — the digest of the last write stays in the
`ontology_hash:<slug>` setting — so an idle project costs the page one read.
A project with no graph database is skipped; if its database goes away the
last copy stands rather than being blanked. The rules let anyone granted the
project read it. The page's graph view carries the two controls the local one
has: a time period (only the nodes and edges added in the window) and a
multi-select of the usernames that added edges.

## Improvement opportunities

- **Download tokens outlive a revoked grant.** Someone removed from a project
  keeps any file URL they already had until the object is re-uploaded.

- **Approvals stay local.** A task waiting on a tool approval shows "waiting
  for the operator" on the page and nothing more; only questions can be
  answered remotely.
- **Approvals on subtasks stay local too.** The Subtasks tab answers a
  subtask's questions and sends it messages; a tool approval still needs the
  operator.
- **The graph is cut to the root.** What a remote task started, at any depth,
  is mirrored, and so is a task it asked for a change (`continue_task`), but
  only that task's attempts from the request on: its history, and tasks it
  merely waited on, stay local. A change taken live by a running attempt (no
  new attempt) does not appear. The page's Task graph view draws the mirrored
  days — every task of the project, a day at a time — so the whole project is
  there; what a single task's tree omits is its own history before the request.
- **The costs carry no throughput.** The usage rows are mirrored, the timed
  model calls are not: the dashboard's bars and drills are exact, its rates
  read none.
- **The idea decisions are as fresh as the mirror.** A decision is taken by
  whichever machine pulls the message, and its outcome is written at once; the
  badge beside it moves when the mirror carries the new state, up to a tick
  later.
- **The ID token check has a horizon.** A request is believed if its token was
  valid at `publishTime`, which needs the signing key; Google stops publishing
  old keys after some days, so a request that waited longer than that in the
  queue is rejected and has to be sent again.
- **Publishers lag grants by up to two minutes**, and an email with no Google
  account is skipped (`BridgeStatus.refused`) rather than shown anywhere but
  the Settings status.
- **Files are uploaded whole.** A large package re-uploads a file on every
  change; there is no resumable or chunked upload, and nothing past 200 MB.
- **The thread is per person per project**, created on first use; there is no
  way to pick another from the page.
