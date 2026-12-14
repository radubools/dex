# Working in this repository

## Log every finished change to dex in CHANGELOG.md

When a change to dex itself is complete (a new feature or a change to an
existing one), add an entry to `CHANGELOG.md` in the repo root. Do it once the
feature works, not before you start:

- Put it under today's date heading (`## YYYY-MM-DD`, newest first). Add the
  heading if it isn't there yet.
- Write one line that says what changed. Under it, list the files modified on a
  `Files:` line. Give only paths: no line numbers, no code.

**A change on a feature branch (`dex/<issue>`, a power task's pull request)
does not edit `CHANGELOG.md`**: every branch that does conflicts with every
other one. Everything else the change needs is its to edit: dex's source,
skills, tests, scripts, the web UI. Its
record is its Linear issue and pull request, which carry the issue's TL;DR and
description and the run's `report.md`. It does update `design/` when it makes
an important architectural change or fix.

The list is used to port the same changes to destiny, another dex instance on a
different computer. An entry needs enough detail that someone can redo the
change from it alone.

A change that needs stored data brought up to date ships a backfill script in
`scripts/` (`backfill_*.py`), kept in the repo after it has run here. Each
script is rerunnable and has a `--dry-run`, plus a way to undo it where it
overwrites data. The changelog entry names the script and says to run it once
on the other instance. This applies to power tasks too. It does not apply to the
content a task generates (`assets/`, `skills/*/<id>/`).

## Branches: `main`, feature branches, and the local `develop`

`develop` exists only on this computer and is never pushed to GitHub. It
holds everything in `main` plus every change not yet merged into `main` on
GitHub, and it is what is checked out in `~/dex`: the running dex is this branch.

- **A change you make directly** (an agent session working in this
  repository, not a dex task) goes into `main`. Commit it in a worktree cut
  from `origin/main`, so `develop`'s working tree is left alone, and push
  `main` to GitHub. Then merge `main` into the local `develop`
  (`git -C ~/dex merge main`).
- **A change made through dex's power skill** (a power task, or a Linear
  issue dex runs) goes on a feature branch, `dex/<issue>`. dex pushes the
  branch and opens a pull request against `main`, which waits for review and
  merge on GitHub. dex also merges the branch into the local `develop`
  straight away, without waiting for the review, so the change runs here
  first.
- **Restarting after a merge into `develop`.** dex reloads itself when
  `src/dex` changes, which pauses what is running and then resumes it.
  Restart anything else the change needs; the user's servers on 4317 and
  4318 restart themselves.
- **When a pull request is merged on GitHub**, pull `main` and merge it into
  `develop` again. The feature branch is then merged in both places.
- Never push `develop`, and never commit to it directly: it only ever
  receives merges, from `main` and from feature branches.
- **A worktree lacks the checkout's symlinks.** `assets/` and `datasets/`
  are symlinks to the external volumes on this machine, and a worktree cut
  from `origin/main` carries only the tracked `README.md` placeholders, so a
  test that reads the real data fails in it. Connect a worktree before
  testing in one:
  `~/dex/.venv/bin/python ~/dex/scripts/link_worktree.py <worktree>`. It is
  idempotent, refuses to replace a placeholder that has changes of its own,
  and hides the link from `git status` the way the main checkout does
  (`skip-worktree` plus an `info/exclude` line), so the worktree reads as
  clean. `--dry-run` to see what it would do.

## Do not touch the user's running servers

The user runs dex themselves, persistently:

| Port | Process |
|---|---|
| `4317` | the Python server (`.venv/bin/dex`) |
| `4318` | the Vite dev server (`npm run dev:ui`) |

**Never kill, restart, or bind to those ports.** No `pkill -f dex`, no
`lsof -t -i:4317 | xargs kill`, no `.venv/bin/dex` on the default port. Those
processes belong to the user; stopping one interrupts whatever they are doing
and, because the queue is shared through Postgres, can strand a task mid-run.

**dex-api's environment is clean by construction.** pm2 runs it through
`scripts/run_api.py`, which keeps only `DEX_*` and a few basics and takes
`CLAUDE_CODE_OAUTH_TOKEN` from `~/.zshrc`: nothing from the shell that runs
`pm2` (a Claude app session's `ANTHROPIC_BASE_URL` and `CLAUDE_CODE_*` once
failed every task with "Invalid API key") reaches dex or its tasks. Any
restart, and any edit under `src/dex` (the server reloads itself), stops what
is running; dex then marks it paused, or sometimes failed.

To exercise the server yourself, start your own on a different port and against
a different database:

```bash
DEX_PORT=4417 DEX_DATABASE_URL=postgresql://127.0.0.1/dex_test \
  DEX_FAKE_AGENT=1 .venv/bin/dex
```

and stop only that one, by its literal PID:

```bash
kill 12345                 # the number you started; find it with `pgrep -f <pattern>` or `$!`
```

(A power task's `kill` is checked against the process table before the shell
runs it, so it must name a process this task started — one running from its
directory or its worktree — by a number or a pattern; a `$MY_PID` dex cannot
expand is refused. Never a pattern that could match the user's process.)

For the web UI, start a second dev server on your port, pointed at your API:

```bash
cd web && DEX_WEB_PORT=4418 DEX_API_ORIGIN=http://localhost:4417 npx vite
```

(`DEX_API_ORIGIN` is the dev server's default API. The page itself can pick
another from Settings → dex server, kept in the `dex_api` cookie; see
`web/apiServer.ts` and the list in `web/api-servers.json`.
`/__dex/api-server/reset` forgets the choice.) Ports **4400-4499** are yours;
4317 and 4318 are the user's.

Before starting anything, check the port is actually free — a bind failure is
silent in the background and you will end up reading another process's
responses:

```bash
lsof -nP -iTCP:4417 -sTCP:LISTEN
```

## Never spend the user's tokens by accident

`DEX_FAKE_AGENT=1` replays a scripted run instead of calling the model. Set it
for anything that exercises the task pipeline. The real agent authenticates with
the user's Claude subscription, so a run you did not intend costs them usage.
If you change how the queue picks a runner, check `_runner_for` still honours
the flag — there is a test for it, keep it passing.

## The environment

- Postgres runs via Postgres.app; its binaries are **not on PATH**. Use
  `/Applications/Postgres.app/Contents/Versions/latest/bin/psql`.
- Databases: `dex` (the user's) and `dex_test` (tests, truncated freely). Do not
  truncate or delete from `dex`.
- `manim` on PATH is a pyenv shim for a *different* Python and a different
  version. Always run it as `.venv/bin/python -m manim`, or through
  `dex.tools.render_manim`.
- The venv is not activated by `.venv/bin/dex`, so anything relying on PATH to
  find a tool installed in the venv will not find it. Prefer
  `sys.executable -m <module>` and `importlib.util.find_spec` over
  `shutil.which`.

## Do not leave test output in the project

Running the server against `dex_test` still writes generated packages into the
real `assets/` tree — only the database is separate. Anything a test run
creates there is yours to delete afterwards; cross-check with

```bash
psql -h 127.0.0.1 -d dex -tAc "select distinct coalesce(output_slug, slug) from tasks;"
```

and remove any directory that has no task behind it.

## Checks

```bash
.venv/bin/python -m pytest tests -q          # needs dex_test
cd web && npx tsc --noEmit -p tsconfig.json
npx playwright test --config web/playwright.config.ts   # UI navigation, against the dev UI on :4318
```

The browser tests (`web/e2e`) answer the API from fixtures inside the
browser: no sign-in, nothing on the server touched. Navigation is one
history (`web/src/navigation.ts`): a handler the reader triggers calls `go()`
before it changes what is shown, so the place becomes a step that back (the
browser's, or a pane's ‹ on a phone) returns to; changes the app makes by
itself replace the current step instead.

## iMessages to the operator

The `imessage` skill (`skills/imessage/`, on in every project) lets a task text
the operator's phone: `<python> -m utils.imessage "text"`, or
`imessage.send(text)` from `utils`. The number is `DEX_IMESSAGE_TO`, else
`notify.imessage` in `~/.dex/router.json`; it goes through Messages.app with
`osascript`. The model router texts the same number on its own when an API key
starts or stops using the local models (`scripts/router_notify.py`, checked
every 5 minutes). Each message buzzes the operator's phone: send one only when
asked to, or when a long run ends or is blocked on them, and never in a test
(mock `imessage.send` or `router_notify.imessage`).

## Power tasks

A **power task** (`scope = 'power'`, the `power` skill) makes a code change
anywhere: dex or any other directory, without asking. It never makes content
(`_power_refusal` in `permissions.py`), and it starts no tasks. Any task starts
one with `start_power_task` and waits for it; by hand:
`scripts/enqueue_task.py --project ml --thread Power --create-thread --power --title … --problem …`.
It builds and tests dex in a worktree, then merges into the main checkout as
its last step: one safe reload, which resumes whatever is running.
