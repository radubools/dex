// Everything the application reads and writes. Nothing in the cloud runs code:
// Firestore is written only by local dex (src/dex/remote.py) and is read-only
// here (../../terraform/firestore.rules); requests and answers are published
// straight to the Pub/Sub topic with the person's own Google token;
// attachments and results live in the files bucket (storage.rules).
//
// Firebase itself comes from the shell (`init`), so this bundle imports it
// only for types.
import type { User } from 'firebase/auth'
import type { Timestamp } from 'firebase/firestore'
import type { AppContext, Fb, Profile } from '../firebase'
import type { KgGraph } from '../../../../web/src/types'
import { NO_PUBSUB, forgetToken, setNeedConsent } from '../tokens'

export type Project = {
  slug: string
  name: string
  description: string
  /** Machines polling this project's queue, by name, with when they last did. */
  machines: Record<string, { seen?: Timestamp }>
}

export type TaskFile = {
  path: string
  size: number
  available: boolean
  object: string
  /** Download URL (with a token) once uploaded; and what dex's viewers would
   *  ask its server for, worked out by local dex (src/dex/remote.py). */
  url?: string
  widget?: { name: string; title: string; description: string; version: string; built: boolean; url: string }
  table?: string
  animation?: Record<string, unknown>
}

/** A file uploaded to the bucket, named by the SHA-256 of its bytes. */
export type Attachment = { id: string; name: string; size: number }

export const MAX_ATTACHMENT_BYTES = 100 * 1024 * 1024

export type Question = { id: string; text: string; options: string[] }

export type Task = {
  id: string
  project: string
  email: string
  title: string
  problem: string
  state: string
  activity?: string
  machine?: string
  createdAt?: Timestamp
  updatedAt?: Timestamp
  summary?: string | null
  error?: string | null
  files: TaskFile[]
  attachments?: Attachment[]
  attempts?: number
  /** The question the task is waiting on, if any. */
  question?: Question | null
  /** "task" (sent from this page) or "chat" (a game chat). */
  kind?: 'task' | 'chat'
  /** The root and every task under it, at any depth, each attempt a node. */
  graph?: RemoteGraph
  /** Chain ids of every mirrored subtask (`subtasksOf`), oldest first. */
  subtasks?: string[]
  /** What an idea's approve/reject from the page came to, once dex has taken
   *  the decision (`decideTodoRemote`): the badge, or the refusal and why. */
  todoDecision?: TodoDecision
  /** Whether this is a proposed todo waiting on a decision, and what its
   *  approval stands at (`null` while none was made). */
  proposed?: boolean
  approval?: string | null
  /** Who asked for it: the page's sender, or the creator in local dex. */
  createdBy?: string | null
}

/** One attempt in a root's `graph`: the shape of local dex's
 *  /api/tasks/<id>/family nodes, less what only dex has (`kind` is added by
 *  whoever draws it). `chain` is the first attempt's id; the root's is the root. */
export type GraphNode = {
  id: string
  chain: string
  title: string
  slug: string
  state: string
  activity: string | null
  attempt: number
  threadTitle: string | null
  /** Epoch seconds. */
  createdAt: number | null
  /** Waiting on an open question. */
  question: boolean
}

export type RemoteGraph = {
  nodes: GraphNode[]
  edges: { from: string; to: string; kind: 'attempt' | 'started' }[]
}

/** A task under a root (projects/<p>/tasks/<root>/subtasks/<chain>), its
 *  attempts folded into one doc like a root's; state, activity and question
 *  are its latest attempt's. */
export type Subtask = {
  id: string
  root: string
  /** Chain of the task that started it (the root's id for a direct child). */
  parent: string
  title: string
  slug: string
  threadTitle?: string
  state: string
  activity?: string
  attempts?: number
  question?: Question | null
  summary?: string | null
  error?: string | null
  files: TaskFile[]
  createdAt?: Timestamp
  updatedAt?: Timestamp
}

export type TaskEvent = { id: string; seq: number; kind: string; text: string; ts?: Timestamp }

export type Request = {
  id: string
  title: string
  status: 'accepted' | 'rejected'
  email?: string
  reason?: string
  taskId?: string
  createdAt?: Timestamp
}

let fb: Fb
let ctx: AppContext

export function init(context: AppContext) {
  ctx = context
  fb = context.fb
}

export const signOutNow = () => fb.a.signOut(fb.auth)

const me = (user: User) => (user.email ?? '').toLowerCase()

function project(slug: string, data: Record<string, unknown> | undefined): Project {
  return {
    slug,
    name: (data?.name as string) || slug,
    description: (data?.description as string) || '',
    machines: (data?.machines ?? {}) as Project['machines'],
  }
}

/** The projects this person may use: every served one for an admin, else
 *  those their users/<email> entry names (served or not). */
export async function myProjects(profile: Profile): Promise<Project[]> {
  const { f, db } = fb
  if (profile.role === 'admin') {
    const snap = await f.getDocs(f.collection(db, 'projects'))
    return snap.docs.map((d) => project(d.id, d.data())).sort((a, b) => a.name.localeCompare(b.name))
  }
  const slugs = Object.entries(profile.projects).filter(([, on]) => on).map(([slug]) => slug)
  const found = await Promise.all(
    slugs.map(async (slug) => project(slug, (await f.getDoc(f.doc(db, 'projects', slug))).data())),
  )
  return found.sort((a, b) => a.name.localeCompare(b.name))
}

/** The project's tasks; with `since`, only those changed after it (one read
 *  when nothing did, rather than one per task every 15 seconds). */
export async function tasksOf(slug: string, since?: Timestamp): Promise<Task[]> {
  const { f, db } = fb
  const tasks = f.collection(db, 'projects', slug, 'tasks')
  const snap = await f.getDocs(
    since
      ? f.query(tasks, f.where('updatedAt', '>', since), f.orderBy('updatedAt'), f.limit(100))
      : f.query(tasks, f.orderBy('createdAt', 'desc'), f.limit(100)),
  )
  return snap.docs.map((d) => ({ files: [], ...d.data(), id: d.id }) as unknown as Task)
}

/** One page of the Chat list. */
export const PAGE_SIZE = 50

export type TaskPage = { tasks: Task[]; cursor: Timestamp | null }

/** One page of a project's tasks, newest first — a page of the walk back in
 *  time. Firestore has no offsets: a page is read with `startAfter` the
 *  previous page's last task's `createdAt`, so the pages are walked in order
 *  (the app caches what it has read). `after` omitted: the newest page. */
export async function tasksPage(slug: string, after?: Timestamp): Promise<TaskPage> {
  const { f, db } = fb
  const docs = (await f.getDocs(
    f.query(f.collection(db, 'projects', slug, 'tasks'),
            f.orderBy('createdAt', 'desc'), f.limit(PAGE_SIZE),
            ...(after ? [f.startAfter(after)] : [])),
  )).docs
  const last = docs.length ? docs[docs.length - 1].get('createdAt') : undefined
  return {
    tasks: docs.map((d) => ({ files: [], ...d.data(), id: d.id }) as unknown as Task),
    cursor: (last as Timestamp | undefined) ?? null,
  }
}

/** What dex said about this person's requests: accepted (with the task) or rejected (with why). */
export async function myRequests(slug: string, user: User): Promise<Request[]> {
  const { f, db } = fb
  const snap = await f.getDocs(
    f.query(f.collection(db, 'projects', slug, 'requests'), f.where('email', '==', me(user)), f.limit(100)),
  )
  return snap.docs
    .map((d) => ({ ...d.data(), id: d.id }) as Request)
    .sort((a, b) => (b.createdAt?.toMillis() ?? Date.now()) - (a.createdAt?.toMillis() ?? Date.now()))
}

export async function eventsOf(slug: string, task: string, after = 0): Promise<TaskEvent[]> {
  const { f, db } = fb
  const snap = await f.getDocs(
    f.query(
      f.collection(db, 'projects', slug, 'tasks', task, 'events'),
      f.where('seq', '>', after), f.orderBy('seq'), f.limit(500),
    ),
  )
  return snap.docs.map((d) => ({ ...d.data(), id: d.id }) as TaskEvent)
}

/** Every mirrored task under a root, oldest first. */
export async function subtasksOf(slug: string, root: string): Promise<Subtask[]> {
  const { f, db } = fb
  const snap = await f.getDocs(
    f.query(f.collection(db, 'projects', slug, 'tasks', root, 'subtasks'), f.orderBy('createdAt'), f.limit(500)),
  )
  return snap.docs.map((d) => ({ files: [], ...d.data(), id: d.id }) as unknown as Subtask)
}

/** One task under a root, by chain id; null until local dex has mirrored it. */
export async function subtaskOf(slug: string, root: string, chain: string): Promise<Subtask | null> {
  const { f, db } = fb
  const snap = await f.getDoc(f.doc(db, 'projects', slug, 'tasks', root, 'subtasks', chain))
  const data = snap.data()
  return data ? ({ files: [], ...data, id: snap.id } as unknown as Subtask) : null
}

/** A subtask's events after `after`, as `eventsOf` reads a root's. */
export async function subtaskEventsOf(slug: string, root: string, chain: string, after = 0): Promise<TaskEvent[]> {
  const { f, db } = fb
  const snap = await f.getDocs(
    f.query(
      f.collection(db, 'projects', slug, 'tasks', root, 'subtasks', chain, 'events'),
      f.where('seq', '>', after), f.orderBy('seq'), f.limit(500),
    ),
  )
  return snap.docs.map((d) => ({ ...d.data(), id: d.id }) as TaskEvent)
}

/** The project's knowledge graph, mirrored by local dex (src/dex/remote.py)
 *  from the ontology skill's database; null until there is one to mirror. */
export async function ontologyOf(slug: string): Promise<KgGraph | null> {
  const { f, db } = fb
  const snap = await f.getDoc(f.doc(db, 'projects', slug, 'ontology', 'graph'))
  const data = snap.data()
  return data ? ({ project: slug, ...data } as unknown as KgGraph) : null
}

function newId(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(12))
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('')
}

function b64(text: string): string {
  const bytes = new TextEncoder().encode(text)
  let out = ''
  for (const b of bytes) out += String.fromCharCode(b)
  return btoa(out)
}

/** Publish one message to the queue. Pub/Sub cannot say who published, so
 *  the person's Firebase ID token rides along and local dex checks it. */
async function publish(slug: string, body: Record<string, unknown>): Promise<void> {
  const token = await ctx.pubsubToken()
  const idToken = await ctx.user.getIdToken()
  const reply = await fetch(`https://pubsub.googleapis.com/v1/${ctx.config.topic}:publish`, {
    method: 'POST',
    headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
    body: JSON.stringify({
      messages: [{ data: b64(JSON.stringify({ ...body, idToken })), attributes: { project: slug } }],
    }),
  })
  if (reply.status === 401) {
    forgetToken()
    throw new Error('Your Google sign-in for sending expired; send again to renew it.')
  }
  if (reply.status === 403) {
    // Two different refusals: the token lacks the Pub/Sub scope (unticked on
    // Google's consent screen), or the person is not yet a publisher.
    const detail = (await reply.text()).slice(0, 400)
    if (/scope/i.test(detail)) {
      forgetToken()
      setNeedConsent(true)
      throw new Error(NO_PUBSUB)
    }
    throw new Error(
      'You may not send to this queue yet: dex grants that within a couple of minutes of your being authorised. ' +
      `(Google said: ${detail.replace(/\s+/g, ' ').slice(0, 200)})`,
    )
  }
  if (!reply.ok) throw new Error(`Pub/Sub: ${reply.status} ${(await reply.text()).slice(0, 200)}`)
}

async function sha256(file: File): Promise<string> {
  const digest = await crypto.subtle.digest('SHA-256', await file.arrayBuffer())
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, '0')).join('')
}

/** Upload one attachment to the person's own area of the project, under its
 *  SHA-256, and return its id. A file already there (sent before) is not sent
 *  again. `progress` gets 0..1. */
export async function uploadAttachment(
  slug: string, file: File, progress: (fraction: number) => void = () => {},
): Promise<Attachment> {
  if (file.size > MAX_ATTACHMENT_BYTES) throw new Error('Larger than 100 MB')
  const { s, storage } = fb
  const id = await sha256(file)
  const at = s.ref(storage, `projects/${slug}/attachments/${ctx.user.uid}/${id}`)
  const attachment = { id, name: file.name, size: file.size }
  try {
    await s.getMetadata(at)
    progress(1)
    return attachment
  } catch (e) {
    if ((e as { code?: string }).code !== 'storage/object-not-found') throw e
  }
  await new Promise<void>((resolve, reject) => {
    const task = s.uploadBytesResumable(at, file, {
      contentType: file.type || undefined, customMetadata: { name: file.name },
    })
    task.on('state_changed', (snap) => progress(snap.totalBytes ? snap.bytesTransferred / snap.totalBytes : 0),
      reject, () => resolve())
  })
  return attachment
}

/** Publish a request naming its attachments by id. Returns the request id. */
export async function submit(slug: string, title: string, problem: string, attachments: Attachment[]): Promise<string> {
  const id = newId()
  await publish(slug, { kind: 'task', requestId: id, title, problem, attachments })
  return id
}

/** `taskId` is always the root as listed (access is checked on it); with a
 *  `subtaskId` (a chain id from its `subtasks`) the action goes to that
 *  subtask's latest attempt instead of the root's. */
const target = (taskId: string, subtaskId?: string | null) => (subtaskId ? { taskId, subtaskId } : { taskId })

/** More to say to a task: to its run now, or as its next attempt once it has
 *  finished. Attachments go by id, as for a new request. */
export async function followUp(
  slug: string, taskId: string, text: string, attachments: Attachment[], subtaskId?: string | null,
): Promise<void> {
  await publish(slug, { kind: 'followup', ...target(taskId, subtaskId), text, attachments })
}

/** Stop a task: its dex cancels every unfinished attempt. */
export async function stopTask(slug: string, taskId: string, subtaskId?: string | null): Promise<void> {
  await publish(slug, { kind: 'stop', ...target(taskId, subtaskId) })
}

/** Answer the question a task is waiting on. */
export async function answer(
  slug: string, taskId: string, questionId: string, text: string, subtaskId?: string | null,
): Promise<void> {
  await publish(slug, { kind: 'answer', ...target(taskId, subtaskId), questionId, answer: text })
}

export async function fetchFile(object: string): Promise<Blob> {
  return fb.s.getBlob(fb.s.ref(fb.storage, object))
}

/** Whether some machine has polled the project in the last three minutes. */
export function served(p: Project): string | null {
  const now = Date.now()
  const live = Object.entries(p.machines)
    .filter(([, m]) => m.seen && now - m.seen.toMillis() < 180_000)
    .map(([name]) => name)
  return live.length ? live.join(', ') : null
}

// ------------------------------------------------------------- project views
//
// What local dex mirrors beside the tasks (src/dex/remote.py, `mirror_views`):
// the library's package list, the ideas and their small documents, the task
// graph a day at a time, the lineage, the costs, and the guide with the
// skills' docs. All read-only here. An idea's decision is published like any
// other action, and its outcome comes back in the task document.

import type { ModelChoice, PackageEntry, SkillVersion, TagCount, TaskGraph } from '../../../../web/src/types'

/** One mirrored usage row, as `mirror_costs` writes it (short keys: there are
 *  many, and this page is the only reader). */
export type UsageRow = {
  t: string
  h: number
  s: string
  c: number
  i: number
  cr: number
  cw: number
  o: number
  th: number
  /** Rebuilt from stored events by a backfill, not measured. */
  f: boolean
}

/** A task's fields the cost dashboard lists. */
export type CostTaskInfo = {
  title: string
  slug: string
  model: string | null
  state: string
  createdAt: number | null
  startedAt: number | null
  finishedAt: number | null
  threadTitle: string | null
  code: number
  asset: number
  /** The chain's root: usage is per attempt, task documents are per root. */
  root?: string
}

/** One day of the task graph: the chains with an attempt created in it. */
export type GraphDay = {
  day: string
  since: number
  until: number
  nodes: TaskGraph['nodes']
  edges: TaskGraph['edges']
}

/** What one idea's decision came to, as the task document carries it. */
export type TodoDecision = {
  ok: boolean
  decision?: string
  by?: string
  error?: string
  at?: Timestamp
}

export async function packagesOf(slug: string): Promise<{ packages: PackageEntry[]; tags: TagCount[] }> {
  const { f, db } = fb
  const data = (await f.getDoc(f.doc(db, 'projects', slug, 'views', 'packages'))).data()
  return {
    packages: (data?.packages ?? []) as PackageEntry[],
    tags: (data?.tags ?? []) as TagCount[],
  }
}

export async function ideasOf(
  slug: string,
): Promise<{ log: string | null; logText: string | null; ideas: PackageEntry[] }> {
  const { f, db } = fb
  const data = (await f.getDoc(f.doc(db, 'projects', slug, 'views', 'ideas'))).data()
  // The entries are chunked (a project's ideas with their documents can outgrow
  // a document's megabyte); the main document names how many there are.
  const ideas: PackageEntry[] = []
  for (let i = 0; i < ((data?.entryChunks as number) || 0); i++) {
    const chunk = (await f.getDoc(f.doc(db, 'projects', slug, 'views', 'ideas', 'entries', String(i)))).data()
    ideas.push(...((chunk?.entries ?? []) as PackageEntry[]))
  }
  return {
    // The row in the list is the log's path, as local dex names it; the text
    // beside it is what this page renders when the row is opened.
    log: data?.logText == null ? null : `ideas/${slug}/IDEAS.md`,
    logText: (data?.logText as string | undefined) ?? null,
    ideas,
  }
}

export async function lineageOf(slug: string): Promise<TaskGraph> {
  const { f, db } = fb
  const data = (await f.getDoc(f.doc(db, 'projects', slug, 'views', 'lineage'))).data()
  return {
    project: slug,
    nodes: (data?.nodes ?? []) as TaskGraph['nodes'],
    edges: (data?.edges ?? []) as TaskGraph['edges'],
  }
}

/** The skills this project has on, with whether each has a doc. */
export async function skillsOf(slug: string): Promise<SkillVersion[]> {
  const { f, db } = fb
  const data = (await f.getDoc(f.doc(db, 'projects', slug, 'views', 'skills'))).data()
  return (data?.skills ?? []) as SkillVersion[]
}

/** The project's guide (its AGENTS.md), as mirrored; null until it is. */
export async function guideOf(slug: string): Promise<string | null> {
  const { f, db } = fb
  const data = (await f.getDoc(f.doc(db, 'projects', slug, 'views', 'guide'))).data()
  return typeof data?.text === 'string' ? data.text : null
}

/** One skill's SKILL.md, as mirrored; null until it is. */
export async function skillDocOf(slug: string, name: string, version: string): Promise<string | null> {
  const { f, db } = fb
  const data = (await f.getDoc(f.doc(db, 'projects', slug, 'views', 'skilldocs', name, version))).data()
  return typeof data?.text === 'string' ? data.text : null
}

/** The days of the task graph a window touches, oldest first: the graph view
 *  steps back a day at a time, and each day is its own document. Days are UTC
 *  days, and the documents tile the timeline, so a window that straddles two
 *  of them merges both. */
export async function graphDaysOf(slug: string, since: number, until: number): Promise<GraphDay[]> {
  const { f, db } = fb
  const dayOf = (ms: number) => new Date(ms).toISOString().slice(0, 10)
  const days: string[] = []
  for (let at = Date.parse(`${dayOf(since * 1000)}T00:00:00Z`); at < until * 1000; at += 86_400_000) {
    days.push(dayOf(at))
  }
  const docs = await Promise.all(
    days.map((d) => f.getDoc(f.doc(db, 'projects', slug, 'views', 'graph', 'days', d))),
  )
  return docs.filter((d) => d.exists()).map((d) => d.data() as GraphDay)
}

/** The project's costs: every usage row and every task they belong to, as
 *  the dashboard's own aggregations are built here from what local dex
 *  mirrors. Null until there is any spend to mirror. */
export async function costsOf(
  slug: string,
): Promise<{ rows: UsageRow[]; tasks: Record<string, CostTaskInfo> } | null> {
  const { f, db } = fb
  const main = (await f.getDoc(f.doc(db, 'projects', slug, 'views', 'costs'))).data()
  if (!main) return null
  const rows: UsageRow[] = []
  const tasks: Record<string, CostTaskInfo> = {}
  const [rowDocs, taskDocs] = await Promise.all([
    Promise.all(Array.from({ length: (main.rowChunks as number) || 0 }, (_, i) =>
      f.getDoc(f.doc(db, 'projects', slug, 'views', 'costs', 'rows', String(i))))),
    Promise.all(Array.from({ length: (main.taskChunks as number) || 0 }, (_, i) =>
      f.getDoc(f.doc(db, 'projects', slug, 'views', 'costs', 'tasks', String(i))))),
  ])
  for (const d of rowDocs) rows.push(...((d.data()?.rows ?? []) as UsageRow[]))
  for (const d of taskDocs) Object.assign(tasks, (d.data()?.tasks ?? {}) as Record<string, CostTaskInfo>)
  return { rows, tasks }
}

/** One task's mirrored document, with its idea decision if one was made. */
export async function taskDocOf(slug: string, id: string): Promise<Task | null> {
  const { f, db } = fb
  const snap = await f.getDoc(f.doc(db, 'projects', slug, 'tasks', id))
  const data = snap.data()
  return data ? ({ files: [], ...data, id: snap.id } as unknown as Task) : null
}

/** An idea's approve or reject, queued like the page's other actions: dex
 *  decides, and writes the outcome -- the badge, or the refusal and why --
 *  to the task's `todoDecision`, which the caller polls for. */
export async function decideTodoRemote(
  slug: string, taskId: string, decision: 'approved' | 'rejected',
): Promise<void> {
  await publish(slug, { kind: 'todo', taskId, decision })
}

// -------------------------------------------------------------------- admin
//
// The page is public and dex's database is not, so every admin change is
// published as an admin message on the queue — local dex checks the sender's
// Firebase token and the admin role, runs it on its own stores, and writes the
// outcome to `adminResults/<id>` for the page to poll. The state the admin
// views read is mirrored under `admin/` (skills, settings, users, projects);
// the design thread's turns under the project's views.

export type AdminSkill = { version: string; updated: number; description: string }

export type AdminState = {
  skills: {
    versions: Record<string, AdminSkill[]>
    projects: Record<string, Record<string, string>>
  }
  settings: {
    global: Record<string, unknown>
    projects: Record<string, { name: string; model: string | null; remote: boolean }>
    skillModels: Record<string, string>
    /** The picker's own lists, mirrored so the page offers what dex offers. */
    models: ModelChoice[]
    defaultModel: string
    efforts: { id: string; label: string; note: string }[]
  }
  users: Record<string, { role: string | null; name: string | null; projects: string[] }>
  projects: { served: string[]; power: string[] }
}

export type AdminResult = {
  id: string
  status: 'ok' | 'error' | 'refused'
  email?: string
  action?: string
  project?: string
  reason?: string
  error?: string
}

/** One mirrored design turn: the request and the task that answers it. */
export type DesignTurn = {
  taskId: string
  problem: string
  state: string
  createdBy: string | null
  createdAt: number
  updatedAt: number
}

/** One admin change: published with an id, and its outcome polled from
 *  adminResults until dex answers — it polls the queue every fifteen
 *  seconds, so the answer lands within a few polls of the change. */
export async function adminCommand(
  slug: string, action: string, args: Record<string, unknown> = {},
): Promise<AdminResult> {
  const id = newId()
  await publish(slug, { kind: 'admin', requestId: id, action, ...args })
  const ref = fb.f.doc(fb.db, 'adminResults', id)
  for (let i = 0; i < 40; i++) {
    const data = (await fb.f.getDoc(ref)).data() as Record<string, unknown> | undefined
    if (data) return { id, ...data } as AdminResult
    await new Promise((resolve) => setTimeout(resolve, 2000))
  }
  throw new Error('dex has not answered this yet — is a machine serving the project?')
}

/** The mirrored admin state, for the admin views; null until dex has
 *  mirrored it (the first tick after the switch, then every two minutes). */
export async function adminState(): Promise<AdminState | null> {
  const names = ['skills', 'settings', 'users', 'projects'] as const
  const docs = await Promise.all(names.map((n) => fb.f.getDoc(fb.f.doc(fb.db, 'admin', n))))
  const parts = docs.map((d) => d.data() as Record<string, unknown> | undefined)
  if (!parts.some(Boolean)) return null
  const [skills, settings, users, projects] = parts
  return {
    skills: (skills ?? { versions: {}, projects: {} }) as AdminState['skills'],
    settings: (settings ?? { global: {}, projects: {}, skillModels: {} }) as AdminState['settings'],
    users: (users ?? {}) as AdminState['users'],
    projects: (projects ?? { served: [], power: [] }) as AdminState['projects'],
  }
}

/** The design thread's turns, in order — the Guide and Skills chat's history. */
export async function designTurns(slug: string): Promise<DesignTurn[]> {
  const doc = await fb.f.getDoc(fb.f.doc(fb.db, 'projects', slug, 'views', 'design'))
  const data = doc.data() as { turns?: DesignTurn[] } | undefined
  return data?.turns ?? []
}
