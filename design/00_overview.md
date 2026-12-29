# 00 · System overview

## Summary

dex is an asynchronous task server that drives the **Claude Agent SDK** to
produce study material — algorithm packages, 3D yoga poses, music scores, or
whatever a project's guide describes. You drive it from a browser or a phone;
the work happens on the machine dex runs on.

A request travels **message → plan → confirmed tasks → agent sessions →
files on disk**, and every step is streamed back to the UI as it happens. A
message that arrives with material attached — a document, a link — gains one
step in front: a **survey** reads the shape of that material so the plan can be
cut out of it rather than guessed at. See [14](14_survey_and_anchors.md).

Only inference leaves the machine, with one exception: a survey may fetch a URL
the operator named, behind a guard that refuses every non-public address. The
agent loop, each tool call, test runs and renders all execute locally in the
task's own directory.

This document is the map. Each feature has its own document:

| Doc | Feature |
|---|---|
| [01](01_auth.md) | Authentication and roles |
| [02](02_task_lifecycle.md) | Task queue and lifecycle |
| [03](03_agent_runner.md) | Agent runner |
| [04](04_planning_chat.md) | Planning chat |
| [05](05_project_design.md) | Projects and the design chat |
| [06](06_widgets.md) | Project widgets |
| [07](07_event_stream.md) | Live event stream |
| [08](08_shared_utilities.md) | Shared utilities |
| [09](09_costs_and_limits.md) | Costs, tokens and usage limits |
| [10](10_data_model.md) | Data model |
| [11](11_animations.md) | Animations |
| [12](12_review_feed.md) | Review feed |
| [13](13_source_material.md) | Source material the operator supplies |
| [14](14_survey_and_anchors.md) | Pre-planning survey and anchors |
| [15](15_skills.md) | Skills — a capability as one copyable directory |
| [16](16_game_chat.md) | Game chat — a game's players talk to its project from inside the game |
| [17](17_locks_and_ports.md) | Locked skill promotion and port leases — concurrent tasks never drop each other's work |
| [18](18_task_dependencies.md) | Task dependencies — a task starts, continues and waits for work in other threads; the task graph view |
| [24](24_todos.md) | Todos and ideation |
| [25](25_line_changes.md) | Line changes |
| [26](26_intent_routing.md) | One chat — every message is routed to its task or thread |
| [30](30_context_window.md) | A task agent's context window — what fills it at start, on resume, from skills and tools, and what summaries replace |
| [31](31_remote.md) | dex-remote — tasks sent from a Google Cloud page through Pub/Sub, run locally, mirrored to Firestore |

---

## Shape of the system

```mermaid
flowchart LR
    subgraph client [Browser or phone]
        UI["React UI"]
    end
    subgraph host [The machine dex runs on]
        WEB["dex-web :4318<br/>Vite — proxies /api and /widgets"]
        API["dex-api :4317<br/>FastAPI · serves built UI"]
        Q["Queue<br/>workers claim from Postgres"]
        R["Runner<br/>one agent session per task"]
        CLI["Claude Code CLI<br/>subprocess over stdio"]
        FS[("assets/project/package/")]
        WG[("widgets/")]
        DS[("datasets/project/")]
        WA["AssetWatcher"]
        UW["UsageWatcher"]
        PG[("Postgres")]
    end
    ANT(["api.anthropic.com"])

    UI -->|HTTP + SSE| WEB
    WEB --> API
    API <--> PG
    API --> Q
    Q <--> PG
    Q --> R
    R --> PG
    R -->|spawns| CLI
    CLI -->|HTTPS inference only| ANT
    API -.->|"a URL a survey was given<br/>(guarded: public addresses only)"| WEBSITE(["the open web"])
    CLI -->|"Read · Write · Bash<br/>pytest · manim · node"| FS
    CLI -->|design turns| WG
    CLI -->|"every task reads and writes"| DS
    API -->|"survey: outline · search · peek"| DS
    WA -.->|watches| FS
    WA --> PG
    UW --> PG
    API -->|static| WG
```

The CLI **cannot run as a separate service**: the SDK spawns it as a child of
the dex process and talks to it over stdio, so there is nothing for a sidecar to
listen on. It ships inside the dex environment.

---

## Modules

```mermaid
flowchart TB
    subgraph http [HTTP surface]
        api["api"]
        authn["authn"]
    end
    subgraph work [Doing the work]
        queue["queue"]
        runner["runner"]
        permissions["permissions"]
        prompts["prompts"]
        planner["planner"]
        designer["designer"]
        surveyor["surveyor"]
        skills["skills"]
        fake["fake_agent"]
    end
    subgraph state [State]
        store["store"]
        db["db · schema.sql"]
        identity["identity"]
        projects["projects"]
        migrate["migrate"]
    end
    subgraph live [Live and derived]
        bus["bus"]
        watcher["watcher"]
        usage["usage"]
        pricing["pricing"]
        widgets["widgets"]
        sources["sources · web_sources"]
        uploads["uploads · local_sources"]
        feed["feed"]
        animation["animation · gifinfo"]
        diffs["diffs"]
    end
    subgraph tools ["tools/ — run by agents or by hand"]
        render["render_manim"]
        utilsapi["utils_api"]
        warm["warm_animations"]
    end

    api --> authn --> identity
    api --> queue --> runner
    runner --> permissions & prompts & pricing & diffs
    api --> planner & designer & surveyor & uploads & skills
    runner -.->|promotes a helper| skills
    surveyor --> sources
    runner -.->|survey scope| surveyor
    api --> feed & animation & widgets
    queue & runner & api & watcher & usage --> bus
    store & identity & projects --> db
    runner -.-> utilsapi
    fake -.->|subclasses| runner
```

| Module | One line |
|---|---|
| `api` | Every HTTP route and the SSE endpoint; wires the app together |
| `game_chat` | The game-chat API: games talk to their project's Chats thread (tokens, CORS, polling) |
| `sql` | Read-only SQL for project widgets |
| `cli` | A thin client for driving the server without the UI |
| `config` | Runtime configuration, all overridable from the environment |
| `models` / `threads` | Task, event and chat-thread models, shared across the layers |
| `diffs` | Unified diffs for editing tools, computed before the edit lands |
| `limits` | A concurrency gate whose ceiling can change while work is in flight |
| `artifacts` | What counts as a generated artifact, and what is scratch beside it |
| `authn` / `identity` | Who is calling and what they may do |
| `queue` | Claims tasks, enforces capacity, pause / resume / archive |
| `linear` | Ideas mirrored to Linear and driven from it: issues, states, priority, issues made there (32) |
| `ship` | A finished mirrored idea as a pull request, a comment on its issue and a merge into the local `develop` (32) |
| `upstream` | GitHub's `main` followed locally: local `main` fast-forwarded, open pull requests brought up to it (conflicts to a follow-up attempt), `main` merged into `develop` (32) |
| `remote` | The dex-remote bridge: pulls a project's Pub/Sub queue, runs requests as local tasks, mirrors one-liners, questions and files to Firestore and the bucket |
| `runner` | One task through the SDK, translated into events |
| `steps` | A tool call in words: the title its event carries, paths cut short |
| `summary_links` | The files a closing summary names that exist, for the panel to link |
| `antigravity` / `opencode` / `codex` | Tasks on the Google, OpenCode Go and ChatGPT subscriptions, through their CLIs, as SDK messages (27, 28, 29) |
| `permissions` | What a task may do without asking |
| `sandbox` | The kernel sandbox that keeps an ideation run's shell commands from changing anything |
| `prompts` | System prompts and briefs |
| `planner` | Message → plan of tasks |
| `router` | Which task or thread a message belongs in |
| `once` | One tool-less completion for the planner and the router, on the harness the model lives on |
| `sources` | A document's shape — outline, search, bounded peek |
| `web_sources` | Fetching a URL, and the guard that refuses most of them |
| `surveyor` | The survey's tool surface, and when a message gets one |
| `uploads` | Material the operator supplies, in `datasets/<project>/` |
| `tables` | One page of a data file or spreadsheet, for the viewer's tables |
| `local_sources` | Linking a directory from elsewhere on the machine, read-only |
| `skills` | A project's helpers and widgets, versioned and shareable |
| `kg` | Reading a project's knowledge graph — the ontology skill's `kg` schema — for the Knowledge graph view and the remote mirror |
| `locks` | Lock, read, write, release: thread and file locks for shared state (skills, port leases) |
| `ports` | Leased TCP ports for task servers, never handed out twice (`python -m dex.ports`) |
| `deps` | Task dependencies: start, continue and wait for tasks in other threads; blocking and waking |
| `todos` | Todos and ideation: work that waits for dex to be idle and gives way to anything else (24) |
| `changes` | Lines of code and of assets each task changed (25) |
| `designer` | Conversation history for design turns |
| `store` / `db` | Reads and writes; schema applied at startup |
| `projects` / `migrate` | Projects, starter guides, design threads, adopting old installs |
| `bus` | Persist-then-deliver event fan-out |
| `watcher` | New files → `asset` events, manifest tags → index |
| `usage` / `pricing` | Limit windows, cost estimates, token accounting |
| `transcripts` | A task's context size from its Claude session transcript, for tasks from before it was kept |
| `throughput` | Input and output tokens per second: times every agent's model calls (prefill, decode) for `task_throughput`, the task panel and the cost dashboard |
| `widgets` | Which widget opens which file |
| `feed` / `animation` / `gifinfo` | The review reel and animation playback |
| `fake_agent` | A scripted runner for offline UI work |

---

## A request, end to end

```mermaid
sequenceDiagram
    autonumber
    actor You
    participant API
    participant Planner
    participant Queue
    participant Runner
    participant Agent as Agent CLI
    participant Disk
    participant Bus

    You->>API: "two sum and an LRU cache"
    opt the message brought material with it
        API->>Queue: a survey task — outline, search, peek
        Queue-->>API: segments, each anchored in the source
        API-->>You: the survey, in the thread
    end
    API->>Planner: split into self-contained problems
    Planner-->>You: plan card — nothing queued yet
    You->>API: confirm (after dropping rows)
    API->>Queue: one task per row
    Queue->>Runner: claim when there is capacity
    Runner->>Agent: brief = project guide + problem
    loop until done
        Agent->>Disk: write, run tests, render
        Agent-->>Runner: text · thinking · tool calls
        Runner->>Bus: events
        Bus-->>You: streamed (SSE)
    end
    Disk-->>Bus: asset events as files appear
    Runner->>Bus: result · cost
```

---

## Processes and ports

```mermaid
flowchart LR
    B["Browser"] -->|":4318"| V["dex-web<br/>vite dev or preview"]
    V -->|"/api/* · /widgets/*"| A["dex-api :4317"]
    B -.->|":4317 directly"| A
    A -->|"/"| DIST["web/dist<br/>built UI"]
    A -->|"/widgets"| W["widgets/*/dist"]
    A -->|"/api"| R["routes"]
```

Both run under pm2 locally (`ecosystem.config.cjs`) and inside one container in
Docker (`ecosystem.docker.config.cjs`), next to a separate Postgres container.
`dex-api` alone is a complete server — it serves the built UI — so the Vite
process exists for UI development and can be dropped in production.

Locally `dex-api` runs with `--reload`, watching only `src/dex/`, with graceful
shutdown capped at 3 seconds: the UI holds an SSE stream open, and uncapped,
uvicorn waited for it forever and the reload never completed.

---

## Startup

```mermaid
sequenceDiagram
    participant L as lifespan
    participant DB as Postgres
    participant ID as IdentityStore
    participant B as EventBus
    participant Q as TaskManager
    participant W as AssetWatcher
    participant U as UsageWatcher

    L->>DB: connect · apply schema.sql
    L->>DB: import legacy JSON threads (once)
    L->>DB: adopt a pre-project install
    opt password sign-in on
        L->>ID: seed the first admin if none
    end
    L->>B: start the single writer
    L->>Q: release orphans · scale workers ·<br/>hold work for 30s
    L->>W: reconcile tags · start watching
    L->>U: check limits · start 5-minute loop
    Note over L: serving
```

Shutdown runs the same list in reverse. **There is no migration tool:**
`schema.sql` is entirely `CREATE … IF NOT EXISTS`, `ADD COLUMN IF NOT EXISTS`
and idempotent `UPDATE`s, applied on every start, so it creates a fresh database
and migrates an old one with the same code. Changes to it must stay additive.

The **30-second hold** after a restart exists because a restart is usually
someone changing something, and the moment after one is the cheapest time to
catch a mistake — before a hundred agents pick up where they left off.

---

## On disk

```mermaid
flowchart TD
    ROOT["repository"] --> SRC["src/dex/"]
    ROOT --> WEBD["web/"]
    ROOT --> WID["widgets/ — tracked sources, dist/ ignored"]
    ROOT --> TPL["AGENTS.template — tracked"]
    ROOT --> ASSETS["assets/ — gitignored"]
    ROOT --> STATE[".dex/ — DEX_STATE"]
    ASSETS --> P["project/"]
    P --> AG["AGENTS.md · widgets.json"]
    P --> UT["utils/ · API.md"]
    P --> PK["package/ …"]
    STATE --> AC["animations/ — speed and slice cache"]
    STATE --> TH["threads/ — legacy JSON, imported once"]
```

`assets/` holds generated material — gigabytes of video and audio that change
with every run — so it is not in git and is backed up separately. A fresh clone
starts with no projects; the first one created is seeded from
`AGENTS.template`.

---

## Decisions that shape everything

| Decision | Instead of | Because |
|---|---|---|
| **Postgres holds the queue** | An in-memory queue | A restart resumes queued work; a crashed run is recoverable, not lost |
| **Events persisted before delivery** | Fan-out only | Reload and reconnect replay full history with a stable cursor |
| **The project guide defines the deliverable** | A spec in dex's prompts | One dex serves unrelated kinds of work |
| **A design turn is a task** | A separate viewer | It inherits streaming, thinking, tools, diffs and questions for free |
| **Capabilities, not role checks** | `if role == …` in routes | Widening a role is one line |
| **Widgets in an opaque-origin sandbox** | Trusting widget authors | The assumption stops being true later; the sandbox is nearly free |
| **Limits and toggles are settings** | Config and restarts | Re-read continuously, changed from the UI |
| **Reporting cannot end a run** | Letting translation errors propagate | A bad cost estimate once failed three real tasks |
| **`DEX_FAKE_AGENT` mirrors the real runner exactly** | A convenient double | A shortcut in the fake once hid a staleness bug from every test |

---

## Testing

Python tests run against a real Postgres (`dex_test`) with a scripted runner, so
they need no credentials or network; sessions sharing one test database are
serialised by a file lock, because two sessions would claim each other's queued
tasks. Widgets have their own Playwright suite. What the tests exercise is the
plumbing — queueing, preemption, replay, resumption — against the scripted
agent. **Reattaching to a real SDK session mid-run is not covered by the
suite**; it is exercised only by real use.

---

## Improvement opportunities

- **The module table is checked; the diagram is not.**
  `test_every_module_appears_in_the_overview` fails when a `src/dex/*.py` has
  no row — it is what caught `local_sources` — but nothing reads the mermaid
  above it, so a module can be in the table and missing from the picture.
- **The "request, end to end" sequence is now one of several.** A message may
  be planned directly, surveyed first, or escalated into pre-planning, and the
  diagram shows only the first. Worth splitting or annotating.

