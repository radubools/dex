# 32 — Ideas in Linear, and pull requests for them

Ideas (design/24: proposed power todos) are mirrored to Linear, and Linear
drives them. A finished idea ships as a pull request, and dex runs it locally
before anyone reviews it.

## Where an idea goes

| dex project | Linear project | Repository |
|---|---|---|
| dex (and power, its project before 2026-12-13) | dex | `~/dex` |
| ml | ml-workshop | `~/games` |
| romans | romans | `~/games` |
| chinese | chinese | `~/games` |
| games (Many Builders) | many-builders | `~/games` |
| investments | investments | none |
| interviews | interviews | none |

An idea whose spec mentions dex — the word itself ("dex's watcher"), or a
path into its own code (`src/dex/`, `~/dex`, `web/src/`) — and that mention
outnumbers game paths goes to Linear's dex project and ships to `~/dex`,
whatever project proposed it (`linear.linear_project_for`). `~/dex/assets`
and `~/dex/ideas` are the projects' content and do not count. The choice is
stored per issue (`linear_issues.project`). `~/.dex/linear.json` can override the team key
(`DEX`), the project map, the home project for issues made in Linear, and
the repositories.

Until 2026-12-13 the four games shared one Linear project, "games";
`scripts/backfill_linear_projects.py` moved their issues to their own
(`LinearSync.move_projects`; `--undo` moves them back).

Ideas whose SPEC.md is gone (about 2,800 ml and power ideas from before
`ideas/` moved, 2026-10-30 to 11-27; only titles survive) are not mirrored.

## States

| dex | Linear |
|---|---|
| pending approval | Backlog |
| approved, not started | Todo |
| answered questions, changed nothing | In Review |
| a comment rejected it | Canceled |
| rejected | Canceled |
| queued, running, waiting, paused (or sent back after starting) | In Progress |
| failed | In Progress, and a comment with the error |
| succeeded, shipped | Done |
| cancelled, archived | Canceled |

Linear to dex (polled every 30 s; dex has no public URL for webhooks):

- **Todo** approves the idea. After a run ended (Done, failed or stopped), it
  starts a follow-up attempt, approved, which runs as soon as nothing else is
  running. The last attempt's report.md and ANSWER.md move to
  `previous/attempt-<n>/`, the issue's shipping record is cleared so it ships
  again (keeping where `dex/<issue>` stood, `ship["since"]`: with the last
  pull request unmerged, only commits the follow-up adds make it a change) (same branch, a new pull request if the old one was merged), and dex
  comments that it picked the issue up. A finished run that has not shipped
  yet is left alone: move it to Todo once it is Done.
- **Comments reach every run.** As a mirrored idea's run starts
  (`linear_context`), dex reads the issue's description and comments. When
  some comment of the operator's has not been shown to any run of the idea
  (`linear_issues.seen_comments`), or the run is a follow-up, it writes
  `FOLLOWUP.md` in the idea's directory, those comments marked NEW, dex's own
  named as dex's, the description set beside SPEC.md when they differ, and
  the brief tells the run to read it first. So a question asked while the
  idea sat in Backlog is seen by its first run, however it was approved. A
  dex's comments are told from the operator's by author when dex signs in as
  its app (below), else by how they begin.
- **Questions come first.** When a NEW comment asks a question, the run only
  answers: it investigates, writes `ANSWER.md`, and changes nothing. dex posts
  the answer as a reply in the thread of the newest new comment ("**dex's
  answer:**", `reply_to` = attempt and comment) and moves the issue to **In
  Review** (`ship["review"]`). The fix waits until the operator moves it back
  to Todo with no question left open. (A run that made a change and answered
  too posts both and goes to Done.)
- **A rejection cancels.** When a NEW comment plainly says the task is not
  to be done, with no hesitation, the run writes why to `REJECTED.md` and
  does nothing else; dex replies with it ("**dex canceled this:**"), marks
  the idea rejected, pushes nothing, and moves the issue to Canceled
  (`ship["rejected"]`). A comment that only doubts the task is a question,
  answered as above. A later comment on the Canceled issue brings it back.
- **A run's question goes to the issue.** When a mirrored idea's run asks the
  operator something (`ask_user`) and parks on it, dex posts it to the issue
  ("**dex has a question:**", the options numbered, a link to answer in dex)
  and reads the issue every 15 s (`relay_question`, `QUESTION_POLL_S`). The
  operator's first reply, in the question's thread or a new comment after
  it, answers it: a bare number picks that option, anything else is given to
  the run as written. An answer given in dex first ends the polling, and dex
  replies on the issue "**Answered in dex:** …". The reply is recorded in
  `seen_comments`, so a later follow-up does not take it for a new request;
  a comment on an In Progress issue moves nothing (`COMMENT_STARTS`).
- **A comment is a Todo.** While dex signs in as its app, a comment of the
  operator's on an issue in Backlog, In Review, Done or Canceled moves it to Todo
  (`_comments`, every tick, from `linear:comments-cursor`; the first tick
  starts it at now), which approves the idea or starts a follow-up. So:
  comment a question, get an answer In Review; reply with another question,
  get another answer; reply "go ahead", get the fix. dex's own comments,
  posted as its app user, wake nothing. With the operator's key this is off:
  the two would be one user, and dex would wake itself.
- **Backlog** takes approval back.
- **Canceled** or **Duplicate** rejects it, and stops a run under way.
- An issue made in Linear, in a mapped project, in Backlog or Todo, becomes an
  idea in its project's home dex project (a "dex project" label can name
  another), with its description as SPEC.md.
- A changed description rewrites SPEC.md while the idea has not started.
  Only a change to the words counts: Linear rewrites the Markdown it is given
  (code spans joined onto one line, `*` bullets, its own emphasis around the
  footer), and adding a link to an issue changes it too (`linear.same_text`).
- **Priority** orders the approved ideas waiting to run (urgent first, none
  last, then the oldest). New ideas get it from their severity: high is High,
  medium is Medium, low is Low, incremental is none.

Each side remembers what it last wrote and read (`pushed_state`,
`seen_state`), so a change is applied once and the two never fight.

Labels: "Code size" and "Asset size" groups (`code ≤100`, `assets ≤1k`, the
estimate's order of magnitude) and a "dex project" group.

## Links both ways

- **Linear to dex.** Each issue has a "dex idea" attachment, and new issues also
  have an "open in dex" link in their footer. Both point at
  `<dex_url>?project=<p>&view=ideas&package=ideas/<p>/<slug>`, which opens the
  idea in the Ideas view (`linear.idea_url`). `dex_url` defaults to
  `http://radus-mac-studio.tail4c49c.ts.net:4318/`, the web UI over Tailscale,
  and `~/.dex/linear.json` can override it. `linear_issues.dex_link` records
  what was linked, so a new address is linked again (60 issues per tick).
- **The pending note.** Each idea carries its issue's address
  (`options["linear"]`, filled in by the sync loop), and a pending idea's task
  panel says it can be approved there or by moving that issue to Todo.
- **dex to Linear.** `/api/ideas` gives each idea its issue (`linear`:
  identifier and URL). The Ideas list shows Linear's mark at the end of the
  row, which opens the issue in a new tab. Linear limits how fast attachments are made apart from
  its hourly budget; when it refuses one, linking waits 10 minutes and the rest
  of the sync carries on (20 links per tick).

## Shipping

The run of a mirrored idea is told (prompts.power_prompt) to work in a
worktree on `dex/<issue>` cut from `origin/main`, commit there, write `report.md`
(Summary, Findings, Reasoning, Changes with one line per file, Testing), and
neither merge nor push. When it succeeds, `ship.py`:

1. pushes the branch over HTTPS with `gh`'s credentials, and opens a pull
   request against `main` (or finds the open one);
2. links the pull request on the issue and posts report.md there as a comment;
   the issue goes to Done;
3. merges the branch into the checkout's `develop`, last. In `~/dex` that
   reloads the server, so the merge runs in its own process session and
   `settle_merges` reads its outcome after the reload. A conflict is aborted
   and commented; the pull request stands.

A run that leaves no branch or no commits, or a project with no repository,
posts its report and goes to Done with no pull request.

`develop` is the branch the checkouts run on: `main` plus every shipped
branch, merged as it ships, and `origin/main` merged in each time. Reviewing
and merging the pull requests on GitHub brings `main` up to it.

## Running it

- Signing in: dex's own OAuth app, else the operator's key, from the
  environment first, then ~/.zshrc (read at each sync, so no restart is
  needed). The app: in Linear, Settings → API → OAuth applications → new
  application "dex", with client credentials turned on; its client ID and
  secret go in ~/.zshrc as `LINEAR_CLIENT_ID` and `LINEAR_CLIENT_SECRET`. dex
  then gets a token by the client-credentials grant (the app acts as its own
  user, takes no seat, 30 days, renewed before it runs out or on a 401), kept
  in `~/.dex/linear-token.json` (mode 600). Without the app, LINEAR_API_KEY:
  everything works except comments moving issues to Todo.
- The switch: setting `linear:enabled`.
- `scripts/backfill_linear_ideas.py` creates the projects and labels, mirrors
  every idea, and turns the switch on; `--undo` archives what it made.

## Improvement opportunities

- **Polling, not webhooks.** A change in Linear reaches dex within 30 seconds.
  A webhook would need a public URL, which a laptop doesn't have.
- **Lost specs.** About 2,800 ml and power ideas have only their titles left
  and are not mirrored. They stay pending in dex, where nothing can approve
  them (approval needs a SPEC.md).
- **Routing by paths.** "About dex" is a count of paths in the spec. An idea
  that changes dex without naming its files stays in its own project's Linear
  project. A `target` field on `add_todos` would be exact.
- **The power skill still says `main`.** Power tasks that are not mirrored
  ideas still fast-forward their branch into the checkout, which is now
  `develop`, and never reach a pull request. Its text ("rebase if `main`
  moved") predates `develop`.
- **Progress is not mirrored.** In Progress says a run is under way, not how
  far it is. dex's activity line could be posted as a comment.
- **One ship at a time.** Shipping waits its turn in the loop; a slow push
  holds the next one.

**Branches leave `CHANGELOG.md` alone, and write no PR.md.** Every branch that
adds to `CHANGELOG.md` (or another running log the whole repository shares)
conflicts with every other one, so a shipping run leaves it alone
(prompts.power_prompt); an edit to `CHANGELOG.md` left on the branch is taken off
in a commit of its own before the push (`ship.keep_changelog_out`). It does update
`design/` for an important architectural change or fix. The Linear issue and the
pull request are the change's record. The issue's description is SPEC.md, which
opens with the TL;DR; the run's `report.md` (Summary, Findings, Reasoning,
Changes, Testing) is dex's comment on it (`ship.pr_text`; a PR.md from older runs
is still read). The pull request's text is both, the issue first (`ship.pr_body`),
and is rewritten each time the branch ships, so a follow-up's report reaches it.

**GitHub's `main` is followed locally** (`upstream.py`). GitHub cannot reach this
computer, so each minute the live loop (never a test's `sync()`), with no ship
under way, fetches `origin/main` for each repository ideas ship to and:
fast-forwards the local `main` (never if it has commits of its own); marks the
shipped ideas whose branch is now in `origin/main` as landed (the repository
merges with merge commits only, so a merged branch is an ancestor); brings each
open pull request's branch up to `origin/main` by merging it in and pushing,
never forcing (a conflict only in `CHANGELOG.md` takes main's copy; any other
starts an approved follow-up attempt with dex's own request to resolve it,
`ship.conflict_main` keeping it to one per `main`; a pull request squashed or
closed on GitHub is dropped); and merges `main` into `develop` in its own
session (a reload in dex's repository), when `git merge-tree` says beforehand
that it is clean. One that would conflict is left alone, noted on the issues
that just landed, and not tried again until `main` moves (`upstream:blocked`).
A repository not on `develop`, or mid-merge, is skipped. A pull request whose
task is running is left to the run, which merges `origin/main` itself.
