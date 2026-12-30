// Development only (dev/fixture.html): mounts the application as the shell
// would, on an in-memory stand-in for the few Firebase calls data.ts makes,
// with a root task whose graph has subtasks, one waiting on a question. What
// the page would publish to Pub/Sub is kept in `window.__published` instead.
import type { AppContext, Fb } from '../src/firebase'
import { mount } from '../src/app/entry'

type Doc = Record<string, unknown>

const now = Date.now()
const ts = (minutesAgo: number) => {
  const ms = now - minutesAgo * 60_000
  return { toMillis: () => ms, toDate: () => new Date(ms) }
}
const secs = (minutesAgo: number) => (now - minutesAgo * 60_000) / 1000

const store = new Map<string, Doc>()
const put = (path: string, data: Doc) => store.set(path, data)
const events = (at: string, list: [kind: string, text: string, minutesAgo: number][]) =>
  list.forEach(([kind, text, ago], i) => put(`${at}/events/${String(i + 1).padStart(12, '0')}`, { seq: i + 1, kind, text, ts: ts(ago) }))

const P = 'projects/ml'
put(P, { name: 'ML', description: 'Fixture project', machines: { studio: { seen: ts(0.2) } } })

const graph = {
  nodes: [
    { id: 'root1', chain: 'root1', title: 'Explain gradient descent', slug: 'gd', state: 'running', activity: 'Waiting on subtasks', attempt: 1, threadTitle: 'Remote', createdAt: secs(40), question: false },
    { id: 'sub1', chain: 'sub1', title: 'Survey sources', slug: 'gd-sources', state: 'succeeded', activity: null, attempt: 1, threadTitle: 'Remote', createdAt: secs(38), question: false },
    { id: 'sub2', chain: 'sub2', title: 'Render the loss surface', slug: 'gd-surface', state: 'awaiting_input', activity: 'Asking which colormap', attempt: 1, threadTitle: 'Remote', createdAt: secs(30), question: true },
    { id: 'sub3', chain: 'sub3', title: 'Write the explanation', slug: 'gd-write', state: 'failed', activity: null, attempt: 1, threadTitle: 'Remote', createdAt: secs(25), question: false },
    { id: 'sub3b', chain: 'sub3', title: 'Write the explanation', slug: 'gd-write', state: 'running', activity: 'Drafting section 2', attempt: 2, threadTitle: 'Remote', createdAt: secs(10), question: false },
  ],
  edges: [
    { from: 'root1', to: 'sub1', kind: 'started' },
    { from: 'root1', to: 'sub2', kind: 'started' },
    { from: 'sub1', to: 'sub3', kind: 'started' },
    { from: 'sub3', to: 'sub3b', kind: 'attempt' },
  ],
}

const R = `${P}/tasks/root1`
put(R, {
  project: 'ml', email: 'someone@example.com', title: 'Explain gradient descent', problem: 'Make an explainer on gradient descent with a figure.',
  state: 'running', activity: 'Waiting on subtasks', machine: 'studio', createdAt: ts(40), updatedAt: ts(1), files: [], attempts: 1,
  kind: 'task', graph, subtasks: ['sub1', 'sub2', 'sub3'],
})
events(R, [
  ['state', 'running', 40],
  ['step', 'Planning the explainer', 39],
  ['say', 'I split this into **three** parts: sources, a figure of the loss surface, and the write-up. I will ask if anything is unclear.', 38.5],
  ['step', 'Started 2 subtasks', 38],
])

const file = (path: string, text: string) => ({
  path, size: text.length, available: true, object: `x/${path}`, url: `data:text/markdown;charset=utf-8,${encodeURIComponent(text)}`,
})
const sub = (chain: string, data: Doc) => put(`${R}/subtasks/${chain}`, { id: chain, root: 'root1', files: [], ...data })
sub('sub1', { parent: 'root1', title: 'Survey sources', slug: 'gd-sources', threadTitle: 'Remote', state: 'succeeded', attempts: 1, question: null,
  summary: 'Found four good sources.', createdAt: ts(38), updatedAt: ts(28), files: [file('sources.md', '# Sources\n\n- Cauchy 1847\n- Ruder 2016')] })
sub('sub2', { parent: 'root1', title: 'Render the loss surface', slug: 'gd-surface', threadTitle: 'Remote', state: 'awaiting_input', activity: 'Asking which colormap', attempts: 1,
  question: { id: 'q1', text: 'Which colormap should the loss surface use?', options: ['viridis', 'magma', 'grayscale'] }, createdAt: ts(30), updatedAt: ts(5) })
sub('sub3', { parent: 'sub1', title: 'Write the explanation', slug: 'gd-write', threadTitle: 'Remote', state: 'running', activity: 'Drafting section 2', attempts: 2,
  question: null, createdAt: ts(25), updatedAt: ts(2) })
events(`${R}/subtasks/sub1`, [['state', 'running', 38], ['step', 'Searching for sources', 37], ['summary', 'Found four good sources.', 28], ['state', 'succeeded', 28]])
events(`${R}/subtasks/sub2`, [['state', 'running', 30], ['step', 'Sampling the loss surface', 29], ['question', 'Which colormap should the loss surface use?', 5], ['state', 'awaiting_input', 5]])
events(`${R}/subtasks/sub3`, [['state', 'running', 25], ['error', 'Ran out of context', 12], ['state', 'running', 10], ['step', 'Drafting section 2', 2]])

put(`${P}/tasks/plain1`, {
  project: 'ml', email: 'someone@example.com', title: 'A task with no subtasks', problem: 'Something small.',
  state: 'succeeded', createdAt: ts(120), updatedAt: ts(100), files: [], summary: 'Done.',
})
events(`${P}/tasks/plain1`, [['state', 'running', 120], ['summary', 'Done.', 100]])

// The admin state the bridge mirrors (remote.py `mirror_admin`), and the
// design thread's turns (`mirror_design`), for the Admin view.
put('admin/skills', {
  versions: {
    ontology: [{ version: 'e16f38', updated: secs(60), description: 'The project’s knowledge graph.' }],
    power: [{ version: '322355', updated: secs(900), description: 'Code changes anywhere.' }],
  },
  projects: { ml: { ontology: 'e16f38' } },
})
put('admin/settings', {
  global: {
    model: 'claude-opus-5-5', effort: 'medium', auto_approve: true, auto_route: false,
    auto_compact: false, compact_follow_ups: false, utility_proposals: false,
    task_concurrency: 2, chat_concurrency: 1, animation_speed: 1,
  },
  projects: { ml: { name: 'ML', model: null, remote: true } },
  skillModels: {},
  models: [
    { id: 'claude-opus-5-5', label: 'Opus 5.5', note: 'most capable', provider: 'claude', available: true },
    { id: 'claude-sonnet-5', label: 'Sonnet 5', note: 'faster, cheaper', provider: 'claude', available: true },
  ],
  defaultModel: 'claude-opus-5-5',
  efforts: [
    { id: 'low', label: 'Low', note: 'fastest, least thinking' },
    { id: 'medium', label: 'Medium', note: 'brief deliberation' },
    { id: 'high', label: 'High', note: 'the usual default' },
  ],
})
put('admin/users', {
  'someone@example.com': { role: 'admin', name: null, projects: ['ml'] },
})
put('admin/projects', { served: ['ml'], power: [] })
put(`${P}/views/guide`, {
  text: '# ML fixture\n\nThe guide the fixture serves to the Guide and Admin views.\n',
  updatedAt: ts(30),
})
put(`${P}/views/design`, {
  turns: [{
    taskId: 'root1', problem: 'Name the epochs the graph should filter on.',
    state: 'succeeded', createdBy: 'someone@example.com', createdAt: secs(50), updatedAt: secs(40),
  }],
})

// The Firebase calls data.ts makes, over `store`.
type Ref = { path: string }
type Query = Ref & {
  filters: { field: string; op: string; value: unknown }[]
  order?: { field: string; dir: string }
  max?: number
  /** A `startAfter` cursor: the sort value to resume from. */
  after?: unknown
}
const value = (v: unknown) => (v && typeof v === 'object' && 'toMillis' in v ? (v as { toMillis: () => number }).toMillis() : v) as number
/** A document as Firestore hands one over: `id`, `data()`, and the field
 *  getter the paged reads use for their cursors. */
const asDoc = (path: string, data: unknown) => {
  const rec = (data ?? {}) as Record<string, unknown>
  return {
    id: path.split('/').pop()!,
    data: () => data,
    get: (field: string) => rec[field],
  }
}
const f = {
  collection: (_db: unknown, ...path: string[]): Query => ({ path: path.join('/'), filters: [] }),
  doc: (_db: unknown, ...path: string[]): Ref => ({ path: path.join('/') }),
  where: (field: string, op: string, v: unknown) => ({ where: { field, op, value: v } }),
  orderBy: (field: string, dir = 'asc') => ({ order: { field, dir } }),
  limit: (n: number) => ({ max: n }),
  startAfter: (cursor: unknown) => ({ after: cursor }),
  query: (col: Query, ...parts: {
    where?: Query['filters'][number]; order?: Query['order']; max?: number; after?: unknown
  }[]): Query => {
    const q: Query = { ...col, filters: [...col.filters] }
    for (const p of parts) {
      if (p.where) q.filters.push(p.where)
      if (p.order) q.order = p.order
      if (p.max) q.max = p.max
      if (p.after !== undefined) q.after = p.after
    }
    return q
  },
  getDoc: async (ref: Ref) => asDoc(ref.path, store.get(ref.path)),
  getDocs: async (q: Query) => {
    let docs = [...store.entries()]
      .filter(([path]) => path.startsWith(`${q.path}/`) && !path.slice(q.path.length + 1).includes('/'))
      .map(([path, data]) => asDoc(path, data))
    for (const { field, op, value: v } of q.filters) {
      docs = docs.filter((d) => {
        const x = value(d.get(field))
        return op === '>' ? x > value(v) : op === '==' ? x === value(v) : true
      })
    }
    if (q.order) {
      const { field, dir } = q.order
      docs.sort((a, b) => (value(a.get(field)) - value(b.get(field))) * (dir === 'desc' ? -1 : 1))
    }
    if (q.after !== undefined) {
      // Everything past the cursor's place in the sort order — the page the
      // list is on, and the one `Older ›` asks for.
      const { field } = q.order ?? { field: 'createdAt', dir: 'asc' }
      const cv = value(q.after)
      let past = false
      docs = docs.filter((d) => {
        if (past) return true
        if (value(d.get(field)) === cv) { past = true; return false }
        return true
      })
    }
    return { docs: docs.slice(0, q.max ?? 1e9) }
  },
}

declare global { interface Window { __published: unknown[] } }
window.__published = []
const realFetch = window.fetch.bind(window)
window.fetch = async (input, init) => {
  const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
  if (url.startsWith('https://pubsub.googleapis.com/')) {
    const body = JSON.parse(String(init?.body)) as { messages: { data: string }[] }
    for (const m of body.messages) {
      const text = new TextDecoder().decode(Uint8Array.from(atob(m.data), (c) => c.charCodeAt(0)))
      const { idToken: _token, ...message } = JSON.parse(text) as Record<string, unknown>
      window.__published.push(message)
      console.info('published', message)
    }
    return new Response('{"messageIds":["1"]}', { status: 200 })
  }
  return realFetch(input, init)
}

const user = { email: 'someone@example.com', uid: 'fixture', getIdToken: async () => 'fixture-id-token' }
const ctx = {
  config: { firebase: {}, topic: 'projects/dex-remote/topics/dex-tasks', pollSeconds: 15 },
  user,
  profile: { role: 'admin', projects: {} },
  fb: { auth: {}, db: {}, storage: {}, a: { signOut: async () => {} }, f, s: {} } as unknown as Fb,
  pubsubToken: async () => 'fixture-access-token',
} as unknown as AppContext

window.confirm = () => true
mount(document.getElementById('root')!, ctx)
