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
   - An answer, follow-up or stop naming a task this machine did not accept
     raises `NotHere` and is nacked: machines serving a project share its
     subscription, and Pub/Sub redelivers it to the one that has the task.
3. For each `remote_tasks` row that is not `settled`: read new events of the
   task's chain and write them as one-liners (`summarize`: state changes, one
   line per tool step, questions and answers, errors, the closing summary — no
   prose, thinking, inputs or outputs); upload changed package files and list
   them as available once uploaded. Nothing is written when nothing changed, so
   the page's incremental poll costs one read. Once a task, everything under
   it, and its graph are all done and mirrored, the row is marked `settled`
   and the mirror pass skips it — a finished remote task costs no query per
   tick, whatever the age of the rest. A task under it going live again (a new
   attempt, or a resume or restart in place) clears the flag (`TaskStore`), so
   a continued task is mirrored again.

## Table

`remote_tasks(task_id, project, request_id UNIQUE, email, last_seq,
last_state, files, done)`: `request_id` keeps a redelivered message from
queueing twice; `last_seq` is how far the events are mirrored; `files` is what
was uploaded (`path → [size, mtime_ns]`); `settled` marks a row the mirror
pass no longer polls (see above).

## Viewers

The page shows files with dex's own viewers. `remote/web/vite.app.config.ts`
imports `web/src/components/Viewer.tsx`, `FamilyGraph.tsx` and
`KnowledgeGraph.tsx` (and what they import) into the app bundle, redirecting
their `../api` and `../assetChanges` to `remote/web/src/app/viewers/` and
building their CSS from `web/src/styles.css` (rules naming a class those files
use, scoped under `.dex-viewer`). Files sit under a made-up root `pkg/`.
`sync_files` supplies what dex's server answers on request: a Firebase download
token per object (the URL is in the task's `files` list, readable only by
people granted the project), the widget per file (`widgets.resolve_many` on the
real asset path; the bundle uploaded once per build, remembered in the
`remote_widgets` setting), a table sidecar (`tables.read_page`, up to 5,000
rows a sheet, 8 MB) and animation info (`animation.describe`; a GIF gets no
sections and one speed, as re-timing is server-side). Mermaid loads from
jsDelivr at dex's version, because the bundle is one module imported from a
blob URL and cannot load chunks of its own.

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
  new attempt) does not appear.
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
