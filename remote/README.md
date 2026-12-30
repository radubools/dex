# dex-remote

A web page on Google Cloud where people you authorise can send tasks to a dex
running on your own machines, answer the questions those tasks ask, and follow
them to their summary and files. **Nothing in the cloud runs code**: Firebase
Hosting serves the sign-in page on the project's own `firebaseapp.com` domain
— why, in *The page* below — a public bucket keeps a copy of it, Firebase
holds who may use it and a read-only mirror of each task, Pub/Sub is the
queue, and a private bucket holds the application, attachments and results.
Tasks run on your machines exactly like any other dex task.

```
 browser ──sign in (Firebase Auth, Google)──────────────► users/<email> in Firestore?
   │                                                         no → "Not authorised"
   │  yes: app/app.js from the private bucket (Storage rules)
   │
   ├─ publish {task | answer} + ID token ──► Pub/Sub dex-tasks ──► dex-tasks-<project> (one per project)
   │   attachments ──► files bucket                                      │ pulled every 15 s
   │                                                                     ▼
   │                                             local dex (Settings: "Take tasks from dex-remote")
   │                                               checks token + users/<email>, runs the task here
   │                                                                     │
   └─ polls every 15 s ◄── Firestore projects/<p>/tasks/<id> (+ events) ◄┘ one-liners, summary, question
       downloads       ◄── files bucket projects/<p>/tasks/<id>/files/… ◄┘ uploaded as they appear
```

| Piece | Where | Who may write | Who may read |
|---|---|---|---|
| Sign-in shell | Firebase Hosting `dex-remote-web` — the page to hand out is `https://dex-remote.firebaseapp.com` (*The page* below); the `dex-remote-web` bucket keeps a copy | deploy.sh (Hosting), Terraform (bucket) | anyone (holds no data) |
| Application | `dex-remote-files/app/app.js` | Terraform | authorised users |
| Who is authorised | Firestore `users/<email>` | **you, by hand** | that user |
| Served projects, tasks, steps | Firestore `projects/…` | local dex | users granted the project |
| Queue | Pub/Sub `dex-tasks` | authorised users (IAM, synced by dex) | local dex |
| Attachments | `dex-remote-files/projects/<p>/attachments/<uid>/<sha256>` | their sender | sender, local dex |
| Results | `dex-remote-files/projects/<p>/tasks/<id>/files/…` (+ `view/` tables) | local dex | users granted the project (download URLs in the task's file list) |
| Idea documents | `dex-remote-files/projects/<p>/views/ideas/<slug>/files/…` | local dex | users granted the project (URLs in the ideas document) |
| Widget bundles | `dex-remote-files/projects/<p>/widgets/<skill>/<version>/<widget>/<build>.js` | local dex | users granted the project (same) |

Local dex uses one service account, `dex-local`, with full read/write on
Firestore, the files bucket and Pub/Sub, and the right to deploy the page to
Hosting (`roles/firebasehosting.admin`).

## The page

The page is served from Firebase Hosting, on the project's own authDomain
domain: **https://dex-remote.firebaseapp.com** (`dex-remote.web.app` and the
bucket address serve the same build). That domain is the one sign-in runs
on, and it is the reason the page lives there: the SDK loads the auth
helper (`__/auth/iframe`, `__/auth/handler`) from the authDomain in an
iframe, and every mainstream browser partitions a cross-site iframe's
storage (Chrome 115+, Firefox 109+, Safari 16.1+) — served from the bucket,
the helper is third-party, loses the state it wrote, and sign-in fails with
*"Unable to process request due to missing initial state"*. Served from the
authDomain itself the helper is first-party, and every browser works. The
bucket copy stays for addresses already handed out; it signs in only where
cross-site storage is left alone.

Terraform owns the Hosting site; `deploy.sh` uploads the build to it with
the `dex-local` service account and the Firebase CLI (the CLI owns the
versions — Terraform cannot upload the files).

## Authorising people

In the [Firebase console → Firestore](https://console.firebase.google.com/project/dex-remote/firestore),
collection `users`, add a document whose **id is the person's Google email in
lower case**:

| field | value |
|---|---|
| `role` | `"user"` or `"admin"` (string) |
| `projects` | map of project slug → `true`, e.g. `{ ml: true }` (ignored for `admin`) |
| `name` | optional |

- `user` sees and sends to the projects in `projects`, if some dex serves them.
- `admin` sees every project some dex serves. It is not a dex admin: no
  designer, no settings, nothing beyond sending tasks and answering questions.
- No document, or any other role (e.g. `"disabled"`): the page shows only
  "Not authorised" and the application is never sent to them.

A newly authorised person can read at once, and can send within about two
minutes, once a dex has added them to the topic's publishers. Removing them
takes effect on their next read, and their publish permission goes at the
next sync.

Google shows new users an "unverified app" warning, because the page asks for
Pub/Sub access. That is expected for a private app; *Advanced → continue*.

## Serving a project from a machine

1. `remote/setup-local.sh` writes `~/.config/dex/remote.json` and the
   `dex-local` key `~/.config/dex/remote-sa.json`. Copy both files to every
   other machine that should serve (`scp ~/.config/dex/remote*.json studio:.config/dex/`).
2. Restart that machine's dex (the bridge reads the config at start).
3. Open the project in dex → Settings → **Take tasks from dex-remote for
   `<project>`**. It is off for every project until you turn it on.

Each project gets its own Pub/Sub subscription; two machines serving the same
project share it, and each request goes to one of them. Any dex with the
config makes one for every project in Firestore `projects`, served or not,
within two minutes of it appearing there, so a request sent while no machine
serves its project waits in the queue for up to 7 days. (Pub/Sub keeps a
message only for subscriptions that existed when it was sent: one sent to a
project in the first two minutes after it was added, before any dex has
synced, is lost.)

Attachments upload to the bucket the moment they are picked (or dropped on
the composer), each named by the SHA-256 of its bytes: its attachment id. A
request carries only the ids. Local dex uses a copy it already has, either one
it downloaded before (`datasets/<p>/remote/attachments/<id>/`) or any file in
the project's data with the same contents, and downloads only what it lacks,
checking the bytes against the id. A file already in the bucket is not
uploaded again.

Files open in dex's own viewers: the same components as dex's Library
(`web/src/components/Viewer.tsx` and what it uses), built into the page with
their API pointed at the bucket (`web/src/app/viewers/`). So a package shows
its widget slideshow, its files by kind and its explanation, and each file
opens as in dex: project widgets (a pose, a score), video with its sections,
tables, Markdown with diagrams, code, HTML pages. Local dex does ahead of time
what its server does on request there: each file gets a download token, and
the task's file list says which widget opens it (the bundle is uploaded once
per build, under `projects/<p>/widgets/`), a data file's first 5,000 rows, and
an animation's sections. What needs a server stays in dex: a GIF plays at its
own speed, without stepping through sections; a widget cannot save; an HTML
page's relative `import`s and CSS `url()`s are not rewritten (its `src`,
`href` and `fetch` are).

What the page sees of a task: its state, one line per step ("Reading
utils.py", "Running tests", the agent's own short description of a shell
command, never the command, its output, the agent's prose or its thinking),
the questions it asks and their answers, the closing summary, and the package's
files. Anyone granted the project can follow up on a task from its Activity
tab: a running task takes the message at its next step, a finished one
continues as its next attempt, as with dex's own follow-up box. The square button beside Send stops a running task, as dex's own Stop does. Tool *approvals* stay with the operator in local dex.

### Subtasks

A task that starts others (`start_task`, design/18) brings them along: every
task under a remote task, at any depth, is mirrored under it (and so is a task
it asked for a change with `continue_task`, from the attempt that change
started)
(`projects/<p>/tasks/<root>/subtasks/<chain>` with its own `events`, one
document per task with its attempts folded in), and the root's document
carries its `graph` (`{nodes, edges}`, the shape of local dex's
`/api/tasks/<id>/family`, cut to what is under the root) and the list of
`subtasks`. The page's **Subtasks** tab draws that graph with dex's own
`FamilyGraph`; opening a node shows the subtask as a task (its steps, files,
open question), and its answer box, follow-up box and Stop act on that
subtask: the message names it in `subtaskId`, and local dex accepts only a
subtask it mirrored under that root. The graph is rewritten only when a task
appears or changes state, not for every step.

### Game chats and the native games

The native games (`~/games/native`, iOS and macOS) talk to dex only through
this backend; they never connect to a dex directly.

- **Sign-in.** Google refuses its sign-in inside an embedded web view, so the
  app's Swift shell signs in (`ASWebAuthenticationSession` + PKCE with the
  game's iOS OAuth client, asking for the Pub/Sub scope), exchanges the Google
  ID token for a Firebase one (`accounts:signInWithIdp`), keeps both refresh
  tokens in the Keychain and hands fresh tokens to the game's JavaScript. Each
  game is a Firebase Apple app (`native_games` in Terraform; Firebase makes its
  iOS OAuth client and an API key restricted to the app). `terraform output
  native_games` lists the values each target's Info.plist needs. Access is the
  same `users/<email>` list as the page.
- **Messages.** A player's message is a Pub/Sub `chat` request
  (`{kind: "chat", requestId, text, title?, todo?, context?}`): local dex runs
  it exactly as a message to its game chat (`game_chat.start_chat`), a `chat`
  task in the project's game **Chats** thread with the player's screen as the
  hidden `<dex-context>` block. The game is the project's entry in
  `.dex/game-chat.json`, or else the game under `DEX_GAMES_DIR` (default
  `~/games`) whose `dex-assets.json` names the project. A project with neither is
  refused. Follow-ups carry the context too.
- **What a chat mirrors.** A chat root (`kind: "chat"` on its document), and
  the tasks under it, also mirror what the agent says (`say` lines, the hidden
  context removed): a chat's replies are its conversation. Tasks sent from the
  page still never mirror prose.
- Answers, follow-ups and stops from a game work on the chat or on any task
  under it, as from the page.

## First deploy

```bash
remote/deploy.sh            # builds remote/web, applies remote/terraform,
                            # uploads the page to Firebase Hosting
```

Once per project, by hand, because Google offers no API for it:

1. Link a billing account (`gcloud billing projects link dex-remote --billing-account=…`).
2. Add Firebase to the project and accept its terms:
   console.firebase.google.com → *Add Firebase to a Google Cloud project* → dex-remote.
   (deploy.sh then imports it instead of creating it.)
3. Firebase console → Authentication → Sign-in method → **Google** → Enable.
4. Add yourself to `users` (above).

Terraform state is in `gs://dex-remote-tfstate`, so either machine can apply.
Terraform authenticates as whoever `gcloud` is signed in as.

## Costs

Estimated monthly Google Cloud bill (us-central1, list prices, late 2026),
assuming per task: ~100 Firestore writes (steps, state, files), ~500 reads from
someone watching it, ~20 MB of files of which half are downloaded, ~30 uploads.
The Claude usage of the tasks themselves is separate and much larger.

| | 1k tasks/mo | 10k tasks/mo | 100k tasks/mo |
|---|---|---|---|
| Firestore (free: 50k reads, 20k writes per day) | $0 | ~$1.50 | ~$25 |
| Storage: new files that month (20 GB / 200 GB / 2 TB) | ~$0.30 | ~$4 | ~$40 |
| Storage operations | ~$0.15 | ~$1.50 | ~$15 |
| Download egress (100 GB/mo free) | $0 | ~$0 | ~$110 |
| Pub/Sub (10 GiB/mo free) | $0 | $0 | $0 |
| Auth (free under 50k monthly users) | $0 | $0 | $0 |
| **Total** | **< $1** | **~$7** | **~$190** |

Storage accumulates: each month's files keep costing about $0.02/GB-month
until deleted. Set `files_retention_days` in Terraform to delete them from the
bucket after that many days (dex keeps its own copy). Egress depends only on
how much people download. An idle open tab costs ~3 reads per 15 s, and each
serving machine ~1,500 writes a day, both well inside the free tier.

## Files

- `terraform/`: everything in the project; `firestore.rules` and
  `storage.rules` are the access control.
- `web/`: `src/shell.ts` is the public sign-in page; `src/app/` is the
  application bundle (`vite.app.config.ts`).
- `../src/dex/remote.py`: the bridge in local dex; `../tests/test_remote.py`.
