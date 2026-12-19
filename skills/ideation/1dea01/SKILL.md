# ideation — the project's data, explored

An ideation run works the project's data directly: it scouts it, queries
it, writes what it discovers into the project's stores (databases,
knowledge graphs, topic files), and runs the skills that own the data's
machinery. It changes no source code.

## What an ideation run may do, unasked

- Reach any local service and database on this machine (localhost): query
  the project's data stores, write findings into them, call their daemons
  and APIs. Writes outside its own directory on disk stay confined — the
  data lives behind localhost, not in files.
- Run the utilities the project's skills ship (`utils/`), in the venvs
  their guides name.
- Write its own notes, and the project's IDEAS.md (through `log_idea`).
- Start subtasks of the project's data skills (`start_task`) and wait for
  them (`wait_for_tasks`): retrieval, judging, ontology, clustering and
  the like are tracked as their own tasks, in their own threads.

## What waits for the operator

Source code — dex's or any project's. An ideation run never edits code: a
code change is proposed with `add_todos` or `start_power_task`, and both
land in the operator's todo list, where they wait for approval or
rejection. There is a lag until that decision: propose, log it in
IDEAS.md, and carry on with the run — never wait for a proposal, and
never stand over one.

## Thread

Runs of this skill live in the project's **Ideation** thread. The power
skill (code changes) keeps its own **Power** thread, reached from an
ideation run only through the todo list.
