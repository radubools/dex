/** Mirrors the server's event and resource shapes (see `src/dex/models.py`). */

export type TaskState =
  | 'todo' | 'queued' | 'running' | 'awaiting_input'
  | 'succeeded' | 'failed' | 'cancelled'
  /** Stopped mid-run — by dex making room, or by the server dying under it.
      Either way it goes again on its own. */
  | 'paused'
  /** Waiting on tasks it started or continued (design/18): holds no slot, and
      goes again on its own, first in line, when they are all done. */
  | 'blocked'
  /** Taken out of every listing, with everything it built left on disk. */
  | 'archived'

export type Task = {
  id: string
  threadId: string | null
  title: string
  slug: string
  problem: string
  state: TaskState
  activity: string | null
  createdAt: number
  startedAt: number | null
  finishedAt: number | null
  error: string | null
  costUsd: number | null
  turns: number | null
  outputDir: string
  artifacts: string[]
  pending: string[]
  attempt: number
  parentId: string | null
  sessionId: string | null
  resumedFrom: string | null
  outputSlug: string
  /** Where its files are, when not in its package: `ideas/<project>/...`. */
  filesPath?: string | null
  /** A todo's SPEC.md, readable before it runs. */
  specPath?: string | null
  /** The task that proposed or split out this todo. */
  spawnedBy?: string | null
  project: string | null
  model: string | null
  /** True while costUsd is a running estimate, not the agent's own total. */
  costIsEstimate: boolean
  /** Tokens in the context window after the main agent's latest model call. */
  contextTokens?: number | null
  canResume: boolean
  canRerun: boolean
  canRestart: boolean
  canPause: boolean
  /** Claim order among queued work: 1 woken, 2 prioritized by the operator (design/18). */
  priority?: number
  /** Waiting to run, and not prioritized yet. A proposed todo needs approving first. */
  canPrioritize?: boolean
  /** A todo's: only an approved one runs (design/24). */
  approval?: 'pending' | 'approved' | 'rejected' | null
  /** The task's run options as stored (`linear`: a mirrored idea's issue address, design/32). */
  options?: Record<string, unknown>
  /** A todo an ideation task proposed, not started yet. */
  canApprove?: boolean
  canReject?: boolean
  /** Stopped short — paused, failed or cancelled — so it can go again. */
  canContinue: boolean
  canArchive: boolean
  /**
   * Where in the operator's own material this task's work came from, when a
   * survey anchored it there. Shown in the Files tab above what the task
   * produced: the input first, then a divider, then the output.
   */
  anchor?: SourceAnchor | null
}

/**
 * Where in an attached source a task's work is, when a survey found it. Kept
 * in the source's own terms — a PDF has pages, a document has lines — because
 * flattening them to one number reads as nothing to the person clicking it.
 */
export type SourceAnchor = {
  source: string
  label: string
  page?: number
  endPage?: number
  line?: number
  endLine?: number
  heading?: string
  sheet?: string
  url?: string
}

export type PlannedTask = {
  title: string
  problem: string
  slug: string
  anchor?: SourceAnchor | null
}

/** What the pre-planning pass found in the attached material. */
export type SurveySegment = {
  title: string
  summary: string
  extent: string
  anchor: SourceAnchor | null
}

export type Survey = {
  segments: SurveySegment[]
  overview: string
  gaps: string
  single: boolean
}

export type Plan = {
  tasks: PlannedTask[]
  notes: string
  needsClarification: string
  /** Concrete answers offered with the question, as buttons. */
  options?: string[]
}

export type ThreadMessage = {
  id: string
  role: 'user' | 'dex'
  kind: 'text' | 'plan' | 'tasks' | 'error' | 'routed'
  text: string
  data: Partial<Plan> & {
    tasks?: (PlannedTask | Task)[]
    guideChanged?: boolean
    /** A plan of one task from someone's message: it needed no Run. */
    autoStarted?: boolean
    project?: string
    /**
     * The run that wrote this message, when one did. A design turn is a task
     * with no chip in the thread, so this is the only way back to its
     * activity once it has finished.
     */
    taskId?: string
    /** Whether that run failed, so the link says so. */
    failed?: boolean
    /** The full failure, when this message is an error; the body is the summary. */
    detail?: string
    /** Which plan in a sequence this is, when one request needed several. */
    batch?: number
    /** The survey this reply reports, when a pre-planning pass produced it. */
    survey?: Survey
    /**
     * Files attached to this message, by name in the project's `datasets/`
     * directory. The transcript keeps the names only — the agent was given the
     * absolute paths, but showing a wall of them to a reader is noise.
     */
    attachments?: string[]
  }
  ts: number
}

/** Files stored in a project's `datasets/` directory, and where they went. */
export type UploadBatch = {
  project: string
  directory: string
  files: { name: string; path: string; bytes: number }[]
}

export type ThreadKind = 'chat' | 'project_design' | 'main'

/** What a thread is for, so what its tasks are for (design/26). */
export type Intent = 'design' | 'skill' | 'task'

/** Where dex took a message. */
export type Routed = { intent: Intent; threadId: string; threadTitle: string; reason: string; taskId?: string; taskTitle?: string }

export type ThreadSummary = {
  id: string
  title: string
  project: string | null
  kind: ThreadKind
  intent: Intent
  /** The skill it is tied to: that skill's work goes here. */
  skill?: string | null
  createdAt: number
  updatedAt: number
  messageCount: number
  taskIds: string[]
  /** Sum of what the tasks this thread started have cost. */
  costUsd?: number
}

export type Thread = ThreadSummary & {
  messages: ThreadMessage[]
  /** A chat call is in flight for this thread, started by whoever. */
  planning?: boolean
}

type Base = { seq: number; ts: number; taskId: string | null }

export type DexEvent = Base &
  (
    | { type: 'settings'; settings: Settings }
    | {
        type: 'cost'; costUsd: number; estimate: boolean; contextTokens?: number | null
        /** Timed tokens and their seconds for this change (throughput.py);
         * `start` is when they were spent from, for the window's clip. */
        throughput?: { in: number; inS: number; out: number; outS: number; start?: number }
      }
    | ({ type: 'machine' } & MachineReading)
    | ({ type: 'proxy_stats' } & ProxyStats)
    | { type: 'task_message'; message: TaskMessage }
    | { type: 'task_message_delivered'; count: number; startedTaskId: string }
    | { type: 'thread_message'; threadId: string; message: ThreadMessage }
    | { type: 'task_created'; task: Task }
    | { type: 'task_state'; state: TaskState; activity: string | null; error?: string; priority?: number; approval?: Task['approval']; model?: string }
    | { type: 'text'; text: string }
    | { type: 'text_delta'; id: string; delta: string }
    | { type: 'thinking'; text: string }
    | { type: 'thinking_delta'; id: string; delta: string }
    | { type: 'block_end'; id: string }
    | { type: 'tool'; id: string; name: string; title: string; input: Record<string, string>; activity?: string }
    | { type: 'tool_result'; id: string; ok: boolean; output: string }
    | { type: 'diff'; id: string; tool: string; path: string; patch: string; additions: number; deletions: number }
    | { type: 'asset'; path: string; kind: AssetKind; bytes: number; change: string }
    | { type: 'tags'; project: string; slug: string; tags: string[]; removed: boolean }
    | { type: 'package_sizes'; projectSlug: string; slug: string; tags: string[] }
    | { type: 'question'; id: string; question: string; options: string[] }
    | { type: 'question_answered'; id: string; answer: string; auto?: boolean; reuse?: boolean }
    | { type: 'approval'; id: string; tool: string; title: string; input: Record<string, string>; auto?: boolean }
    | { type: 'approval_resolved'; id: string; decision: string; auto?: boolean }
    | { type: 'result'; ok: boolean; durationMs: number; turns: number; costUsd: number; summary: string; links?: Record<string, string> }
    | { type: 'error'; message: string; fatal?: boolean }
    | { type: 'thread_busy'; threadId: string; busy: boolean }
  )

/**
 * What dex's local model proxy read of the Mac and its model server while a
 * task's model ran (scripts/local_model_proxy.py, a `machine` event). Every
 * part can be missing: a Mac without IOReport has no DRAM or GPU figures, a
 * server without `--metrics` no token rates.
 */
export type MachineReading = {
  /** Watts in from the power adapter, the estimate at the wall, and the battery's flow (+ while charging). */
  power?: { adapter_w?: number; wall_w?: number; battery_w?: number; adapter_rating_w?: number | null; fresh_s?: number }
  /** DRAM bandwidth in GB/s: the interval's average, and the band its 95th percentile reached. */
  dram?: Partial<Record<'read' | 'write' | 'total', { avg_gbs: number; p95_gbs: number }>>
  /** The GPU's busy share (0-1), its clock while busy, and the FP16 rate that clock allows. */
  gpu?: { active?: number; mhz?: number; ceiling_tflops?: number; busy_ceiling_tflops?: number }
  /**
   * Watts read without root: the whole Mac from the SMC (`system_w`; `source` says which sensor: the
   * system total on a laptop, the power supply's output on a Mac Studio).
   */
  watts?: { system_w?: number; source?: string }
  /**
   * The model server, over all its requests: tokens per second over the interval (`in_tps`, `out_tps`, idle
   * time included), the FP16 work they take, and each phase's speed while it ran: `prefill_tps` (input tokens
   * per second of prompt reading) and `decode_tps` (output tokens per second of generating).
   */
  tokens?: { in_tps?: number; out_tps?: number; tflops?: number; prefill_tps?: number; decode_tps?: number } | null
}

/**
 * What the model router counted for one task's own requests (a local model's
 * proxy, scripts/model_router.py's /api/tasks, a `proxy_stats` event): its token
 * totals, the milliseconds the server spent reading prompts and generating, and
 * the prompt size of its latest request -- the task panel's token stats for a
 * local model, which the agent's own reports get wrong.
 */
export type ProxyStats = {
  contextTokens: number
  requests: number
  inTokens: number; cachedTokens: number; outTokens: number; reasoningTokens: number
  prefillTokens: number
  prefillMs: number; decodeMs: number
}

export type AssetKind =
  | 'code' | 'markdown' | 'manifest' | 'animation' | 'image' | 'video'
  /** Narration and its captions, produced alongside an animation. */
  | 'audio' | 'captions'
  /** Pages, 3D models, tabular data, music scores, and plain text. */
  | 'page' | 'model' | 'data' | 'midi' | 'text'
  | 'file'

export type AssetEntry = { name: string; dir: boolean; kind: AssetKind; bytes: number }

export type AssetResponse =
  | { kind: 'dir'; path: string; entries: AssetEntry[] }
  | { kind: 'file'; path: string; ext: string; content: string }
  /**
   * The server refused to send it as text. Not a failure: a `.mid` or a `.wav`
   * is opened by playing it or by handing it to a widget, both of which fetch
   * the bytes from `/api/assets/raw` instead.
   */
  | { kind: 'binary'; path: string }

export type Health = {
  ok: boolean
  workspace: string
  assetsDir: string
  model: string
  concurrency: number
  manim: boolean
  autoApprove: boolean
  authenticated: boolean
  running: number
  queued: number
}

/** What dex knows about how much of a Claude limit is gone. */
export type LimitStatus = {
  /** Whether dex is holding work because of it. */
  paused: boolean
  /** 0–1 of the nearest window, or null when no run has reported yet. */
  utilization: number | null
  /** Whether the CLI gave a number, or the figure was inferred from a status. */
  measured: boolean
  /** 'allowed' | 'allowed_warning' | 'rejected', as the CLI last reported. */
  status: string | null
  window: string | null
  resetsAt: number | null
  /** The fraction at which dex stops handing out work. */
  pauseAt: number
  /** Whether an operator decision is standing in for the automatic one. */
  overridden: boolean
  /** The last usage probe: when it ran, and what it cost. */
  probe: { at: number; costUsd: number | null; model: string } | null
}

export type Settings = {
  auto_approve: boolean
  /** Generation work is held; chats and planning still run. */
  paused: boolean
  /** Generation tasks at once. Chat work has its own ceiling and does not
   * draw on this one. */
  task_concurrency: number
  /** Chat turns at once: planner calls and design or survey turns together. */
  chat_concurrency: number
  /** Tasks may ask about promoting a helper into a project's utils/. */
  utility_proposals: boolean
  /** A typed message may be moved to where the router thinks it belongs. */
  auto_route?: boolean
  /** A succeeded task's follow-up starts from a compacted session. */
  auto_compact?: boolean
  /** A follow-up on a succeeded task starts from its summary, not its whole session. */
  compact_follow_ups?: boolean
  model: string | null
  /** How hard a task thinks before acting; null defers to the deployment. */
  effort: string | null
  animation_speed: number
  [projectModel: string]: unknown
}

export type CostTotals = { day: number; week: number; month: number; all_time: number }

export type ModelChoice = {
  id: string
  label: string
  note: string
  /** Whose subscription runs it: Claude's, Google's through Antigravity (design/27),
   * OpenCode Go (design/28) or ChatGPT's through Codex (design/29). */
  provider?: 'claude' | 'antigravity' | 'opencode' | 'codex'
  /** False when it cannot run on this server, with what to do in `unavailable`. */
  available?: boolean
  unavailable?: string
}

export type SettingsResponse = {
  settings: Settings
  costs: CostTotals
  tokens: TokenTotals
  models: ModelChoice[]
  efforts: ModelChoice[]
  project: string
  defaultModel: string
  defaultEffort: string
  running: number
  /**
   * Chat work in flight against the chat ceiling: planner calls, plus the
   * design and survey turns that run as tasks. Generation work is counted by
   * `running` and bounded separately.
   */
  planning: number
  /** Tasks currently parked, whether by a pause or by a lowered limit. */
  paused: number
  limit: LimitStatus
  /** The dex-remote bridge (remote.py); absent for a read-only reader. */
  remote?: RemoteStatus
}

export type RemoteStatus = {
  configured: boolean
  error: string | null
  lastPoll: number | null
  machine: string
  accepted: number
}

export type LinePoint = { bucket: string; series: string; code: number; assets: number }

export type CostPoint = {
  bucket: string
  series: string
  cost: number
  tasks: number
  input: number
  cacheRead: number
  cacheWrite: number
  output: number
  /** The part of `output` spent reasoning. */
  thinking: number
  /** Throughput sums: timed input and output tokens, and their seconds. An older server sends none. */
  timedIn?: number
  inSeconds?: number
  timedOut?: number
  outSeconds?: number
}

export type CostsResponse = {
  totals: CostTotals
  series: CostPoint[]
  /** Lines changed, split the same way. An older server has none. */
  lines?: LinePoint[]
  coverage: { spend: number; with_tokens: number; inferred: number }
  /** Every project with spend, whatever the filter: what it can choose from. */
  projects?: string[]
  /** The first hour with spend, in the server's time. */
  earliest?: string | null
  offset?: number
  period: string
  granularity: string
  group: string
}

/** One task of a slice of the cost chart, with its share of that slice. */
export type CostTask = {
  id: string
  title: string
  slug: string
  project: string | null
  model: string | null
  state: TaskState
  threadId: string | null
  createdAt: number | null
  finishedAt: number | null
  /** Cost and tokens (usage slices), or lines (line slices). */
  cost?: number
  tokens?: number
  input?: number
  cacheRead?: number
  cacheWrite?: number
  output?: number
  thinking?: number
  code?: number
  assets?: number
}

export type CostTasksResponse = {
  tasks: CostTask[]
  /** Every task in the slice, and what they sum to, across all pages. */
  total: number
  cost?: number
  tokens?: number
  code?: number
  assets?: number
  page: number
  limit: number
  sort: string
  source: 'usage' | 'lines'
}

/** A slice of the cost chart, as the drill-down asks for it. */
export type CostSlice = {
  period: string
  granularity: string
  group: string
  projects: string[]
  offset: number
  /** A bucket's start, as `/api/costs` sent it; none is the whole period. */
  bucket: string | null
  /** Some of the group's series; none is all of them. */
  series: string[] | null
  source: 'usage' | 'lines'
}

export type TaskMessage = {
  id: string
  body: string
  createdAt: number
  delivered: boolean
}

export type Topic = {
  slug: string
  title: string
  summary: string | null
  animations: string[]
  solutions: string | null
  tests: string | null
  explanation: string | null
  manifest: { approaches?: { name: string; time: string; space: string }[] } | null
  animation: { frames: number; duration: number; width: number; height: number } | null
  /**
   * Every animation the package has, in order, with how long each runs. A
   * package holds one per approach and the reel plays them in sequence.
   * `duration` is null when it could not be measured.
   */
  clips: { path: string; name: string; duration: number | null }[]
  seenCount: number
  due: boolean
  lastSeenAt: number | null
}

export type FeedResponse = { project: string; projects: string[]; topics: Topic[] }

export type AnimationCheckpoint = {
  index: number
  name: string
  startFrame: number
  endFrame: number
  duration: number
  /** Seconds into the animation; how a video seeks and loops a section. */
  start?: number
  end?: number
}

export type AnimationInfo = {
  /** `video` seeks and loops natively; `gif` is re-encoded server-side. */
  kind?: 'video' | 'gif'
  animation: { frames?: number; duration: number; width?: number; height?: number } | null
  checkpoints: AnimationCheckpoint[]
  /** True when the checkpoints came from the scene's own sections. */
  named: boolean
  speeds: number[]
  defaultSpeed: number
}

export type Project = {
  slug: string
  name: string
  description: string
  createdAt: number
  updatedAt: number
  threads: number
  tasks: number
  /** Its tasks running now (the picker's green dot). */
  running: number
}

export type ProjectsResponse = { projects: Project[]; default: string }

export type GuideResponse = { project: Project; path: string; text: string }

export type DesignReply = { summary: string; changed: boolean }

/** One generated package in a project, as the library lists it. */
export type PackageEntry = {
  slug: string
  displayName: string
  files: number
  /** The package directory, relative to the assets root. */
  path: string
  /** From the package's manifest. Empty for one written before it had tags. */
  tags: string[]
  /** Earned from its tasks (`chat`, `ideation`), not in its manifest, so a manifest change keeps them. */
  earnedTags?: string[]
  /** The newest task that wrote this package: what its Activity tab shows and continues. */
  taskId?: string | null
  /** When its tasks last did anything, in seconds: the Library shows the latest first. */
  lastActivity?: number | null
  /** An idea's Linear issue, when it is mirrored there (design/32). */
  linear?: { identifier: string; url: string } | null
}

/** A tag and how many packages carry it, for the Library's filter pills. */
export type TagCount = {
  name: string
  count: number
}

/**
 * Tokens across every task, with thinking split out.
 *
 * `thinking` is the part of `output` the model spent thinking, not an extra
 * beside it — `thinking + visible === output`. Adding thinking to output
 * double-counts every thought.
 */
export type TokenTotals = {
  input: number
  cache_read: number
  cache_write: number
  output: number
  thinking: number
  visible: number
  /** Tasks whose tokens were recorded, vs. those with only a cost. */
  counted: number
  with_cost: number
}


/** One version of a skill: what it carries, and when it was published. */
export type SkillVersion = {
  name: string
  description: string
  /** Short content hash; it changes whenever anything in the skill does. */
  version: string
  /** Seconds since the epoch, when that version was published. */
  updated: number
  /** Python packages its utils import, beyond the standard library. */
  requires: string[]
  modules: string[]
  widgets: string[]
}

/**
 * A capability, with every version of it on disk.
 *
 * One entry per *name*: an install that has published a skill ten times has
 * one capability, not ten, and the versions are a dropdown rather than ten
 * rows of clutter.
 */
export type Skill = {
  name: string
  description: string
  /** The newest version — what the dropdown opens on. */
  current: string
  versions: SkillVersion[]
  /** Which version each project is on, keyed by project slug. */
  projects: Record<string, string>
}

export type SkillsResponse = { projects: string[]; skills: Skill[] }

/**
 * One node of the task graph (GET /api/dag): a task chain, shown by its latest
 * attempt, or a request, the operator's message whose plan started tasks
 * (its state the most pressing of theirs; `tasks` and `done` count them).
 * The knowledge graph's entities ride the same shape (GET /api/kg, `kind:
 * 'entity'`), so one board draws both: an entity carries its construct in
 * `entityType`, its other names in `aliases`, and its description; the task
 * fields it has no meaning for stay unset.
 */
export type TaskGraphNode = {
  kind: 'task' | 'request' | 'entity'
  id: string
  chain: string
  slug: string
  package: string
  title: string
  state?: TaskState
  activity: string | null
  attempt: number
  threadId: string | null
  threadTitle: string | null
  costUsd: number | null
  createdAt: number | null
  createdBy?: string | null
  contextTokens?: number | null
  finishedAt: number | null
  tasks?: number
  done?: number
  /** Entity nodes (the knowledge graph). */
  entityType?: string | null
  aliases?: string[]
  description?: string | null
  epoch?: string | null
  updatedAt?: number | null
  updatedBy?: string | null
}

/**
 * The active part of a project's task graph: an edge runs from a task to one
 * it waits on, or from a request to a task its plan started (`planned`).
 * The knowledge graph's relations ride the same shape (`kind: 'relation'`),
 * each carrying its label, confidence, and who added it.
 */
export type TaskGraph = {
  project: string
  nodes: TaskGraphNode[]
  edges: { from: string; to: string; kind: 'started' | 'continued' | 'waited' | 'planned' | 'attempt' | 'lineage' | 'relation'; note?: string; origin?: string; id?: string; relation?: string; confidence?: number; epoch?: string | null; createdAt?: number | null; createdBy?: string | null }[]
}

/**
 * A project's knowledge graph (GET /api/kg, and the copy the remote bridge
 * mirrors): the ontology skill's entities as nodes and its relations as
 * edges, in the task graph's shapes. `message` says why it is empty when it
 * is — the project's graph database is not there yet.
 */
export type KgGraph = {
  project: string
  nodes: TaskGraphNode[]
  edges: TaskGraph['edges']
  message?: string | null
}

/** Lineage: the dotted links between tasks that explored the same idea. */
export interface LineageEntry {
  taskId: string
  title: string
  state: string
  kind: string
  note: string
  origin: string
  declaredBy: string | null
  createdAt: string | null
}
export interface LineageResponse {
  taskId: string
  incoming: LineageEntry[]
  outgoing: LineageEntry[]
}
