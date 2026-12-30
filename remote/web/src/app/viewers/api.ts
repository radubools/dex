// What dex's own viewers (web/src/components: Viewer, WidgetHost, the players,
// TableView, Markdown…) import as `../api`, answered from a task's files in the
// bucket instead of from a dex server. vite.app.config.ts points their
// `../api` here; nothing else of theirs changes.
//
// Local dex does, ahead of time, what its server would do on request: it
// uploads every file with a download token (`url`, a capability URL that
// `<img>`, `<video>` and fetch can load without a sign-in header), says which
// widget the project opens it with (its bundle uploaded too), cuts a data
// file's table and reads an animation's sections (src/dex/remote.py,
// `sync_files`). Files live under one made-up root, `pkg/`, so the viewers'
// "beside the file you opened" rules work unchanged.
import type {
  AnimationInfo, AssetEntry, AssetResponse, CostPoint, CostSlice, CostTask, CostTasksResponse, CostsResponse,
  LineageResponse, PackageEntry, TagCount, Task, TaskGraph,
} from '../../../../../web/src/types'
import {
  costsOf, decideTodoRemote, graphDaysOf, ideasOf, lineageOf, packagesOf, taskDocOf,
  type CostTaskInfo, type TodoDecision, type UsageRow,
} from '../data'
import type { TaskFile } from '../data'

export type WidgetInfo = {
  name: string
  title: string
  description: string
  version: string
  built: boolean
  url: string
}

export type TablePage = {
  columns: string[]
  rows: string[][]
  total: number
  offset: number
  limit: number
  sheets?: string[]
  sheet?: string | null
}

type Table = { sheets: string[] | null; pages: Record<string, { columns: string[]; rows: string[][]; total: number }> }

export const ROOT = 'pkg'

let files = new Map<string, TaskFile>()
const listeners = new Set<(path: string) => void>()

/** The task being looked at. Called on every poll; listeners hear of each
 *  file whose upload changed, so an open viewer reloads it.
 *
 *  Files are kept per root: the task's package under `pkg/`, and -- while it
 *  is open -- a library package or an idea's documents under their own root,
 *  so the two do not clobber each other. Setting one root replaces only that
 *  root's files. */
export function setFiles(list: TaskFile[], root = ROOT) {
  const next = new Map([...files].filter(([p]) => !p.startsWith(`${root}/`)))
  for (const f of list.filter((x) => x.available)) next.set(`${root}/${f.path}`, f)
  const changed = [...next.keys()].filter((p) => files.has(p) && files.get(p)!.url !== next.get(p)!.url)
  files = next
  changed.forEach((p) => listeners.forEach((l) => l(p)))
}

export function onFileChanged(listener: (path: string) => void): () => void {
  listeners.add(listener)
  return () => listeners.delete(listener)
}

const clean = (path: string) => path.replace(/^\/+|\/+$/g, '')
const entry = (path: string) => files.get(clean(path))
const ext = (path: string) => path.split('.').pop()?.toLowerCase() ?? ''

export const assetUrl = (path: string) => entry(path)?.url ?? 'about:blank#not-uploaded'

/** No server to re-time a GIF: the file as it is (its info offers one speed). */
export const animationUrl = (path: string, _speed?: number, _segment?: number) => assetUrl(path)

export async function getAnimationInfo(path: string): Promise<AnimationInfo> {
  const info = entry(path)?.animation
  if (!info) throw new Error('no animation info')
  return info as AnimationInfo
}

/** Text the server would refuse as binary: undecodable, or too big to read whole. */
const TEXT_LIMIT = 8 * 1024 * 1024

export async function readAsset(path: string, match?: string): Promise<AssetResponse> {
  const at = clean(path)
  const found = entry(at)
  if (!found || match) {
    const prefix = `${at}/`
    const names = [...files.keys()].filter((p) => p.startsWith(prefix))
    if (!names.length && !found) throw new Error('404 not found')
    const entries: AssetEntry[] = names.map((name) => ({
      name, dir: false, kind: 'other' as AssetEntry['kind'], bytes: files.get(name)!.size,
    }))
    return { kind: 'dir', path: at, entries }
  }
  if (!found.url) throw new Error('not uploaded yet')
  if (found.size > TEXT_LIMIT) return { kind: 'binary', path: at }
  const reply = await fetch(found.url)
  if (!reply.ok) throw new Error(`${reply.status} ${reply.statusText}`)
  const bytes = await reply.arrayBuffer()
  try {
    const content = new TextDecoder('utf-8', { fatal: true }).decode(bytes)
    return { kind: 'file', path: at, ext: ext(at), content }
  } catch {
    return { kind: 'binary', path: at }
  }
}

export async function writeAsset(_path: string, _content: string): Promise<{ ok: boolean; bytes: number }> {
  throw new Error('read-only here: edit it in dex itself')
}

/** The table route, as the viewers pass it back to `readTable`. */
export const assetTableUrl = (path: string) => `table:${clean(path)}?`
export const sourceTableUrl = (_project: string, _name: string) => 'table:?'
export const sourceUrl = (_project: string, _name: string) => 'about:blank#not-here'

const tables = new Map<string, Promise<Table>>()

export async function readTable(
  url: string, page: { offset: number; limit: number; sheet?: string | null; full?: boolean },
): Promise<TablePage> {
  const path = url.slice('table:'.length).split('?')[0]
  const at = entry(path)?.table
  if (!at) throw new Error('415 not a table')
  let table = tables.get(at)
  if (!table) {
    table = fetch(at).then((r) => (r.ok ? r.json() : Promise.reject(new Error(`table ${r.status}`))))
    tables.set(at, table)
    table.catch(() => tables.delete(at))
  }
  const got = await table
  const sheet = page.sheet ?? got.sheets?.[0] ?? ''
  const one = got.pages[sheet] ?? got.pages[Object.keys(got.pages)[0]]
  return {
    columns: one.columns,
    rows: one.rows.slice(page.offset, page.offset + page.limit),
    total: one.rows.length,
    offset: page.offset,
    limit: page.limit,
    ...(got.sheets ? { sheets: got.sheets, sheet } : {}),
  }
}

/**
 * A package's HTML file, framed. Local dex serves the package's directory
 * under a signed URL so the page's relative links work; here every file has
 * its own download URL, so the page's own `src`/`href` attributes are pointed
 * at them, and `fetch`/XHR of a relative path inside it are mapped the same
 * way. (A relative `import` in a module script, or a CSS `url()`, still is not.)
 */
export async function assetPageUrl(path: string): Promise<string> {
  const at = clean(path)
  const found = entry(at)
  if (!found?.url) throw new Error('not uploaded yet')
  const html = await (await fetch(found.url)).text()
  const dir = at.split('/').slice(0, -1).join('/')
  const map: Record<string, string> = {}
  for (const [name, f] of files) {
    if (name.startsWith(`${dir}/`) && f.url) map[name.slice(dir.length + 1)] = f.url
  }
  const doc = new DOMParser().parseFromString(html, 'text/html')
  const resolve = (value: string | null) => {
    if (!value || /^([a-z][a-z0-9+.-]*:|\/\/|#)/i.test(value)) return null
    const rel = new URL(value, 'file:///x/').pathname.slice(3)
    return map[decodeURIComponent(rel)] ?? null
  }
  for (const el of Array.from(doc.querySelectorAll('[src],[href],[poster]'))) {
    for (const attr of ['src', 'href', 'poster']) {
      const url = resolve(el.getAttribute(attr))
      if (url) el.setAttribute(attr, url)
    }
  }
  const shim = doc.createElement('script')
  shim.textContent = `(() => {
    const map = ${JSON.stringify(map).replace(/</g, '\\u003c')};
    const to = (u) => { try { if (typeof u !== 'string' || /^([a-z][a-z0-9+.-]*:|\\/\\/)/i.test(u)) return u;
      const rel = decodeURIComponent(new URL(u, 'file:///x/').pathname.slice(3)); return map[rel] || u } catch { return u } };
    const f = window.fetch; window.fetch = (u, o) => f(typeof u === 'string' ? to(u) : u, o);
    const open = XMLHttpRequest.prototype.open;
    XMLHttpRequest.prototype.open = function (m, u, ...rest) { return open.call(this, m, to(u), ...rest) };
  })()`
  doc.head.prepend(shim)
  const blob = new Blob([`<!doctype html>\n${doc.documentElement.outerHTML}`], { type: 'text/html' })
  return URL.createObjectURL(blob)
}

export async function resolveWidget(path: string): Promise<{ widget: WidgetInfo | null }> {
  return { widget: (entry(path)?.widget as WidgetInfo | undefined) ?? null }
}

export async function resolveWidgets(paths: string[]): Promise<{ widgets: Record<string, WidgetInfo> }> {
  const widgets: Record<string, WidgetInfo> = {}
  for (const p of paths) {
    const w = entry(p)?.widget
    if (w) widgets[p] = w as WidgetInfo
  }
  return { widgets }
}

// ---------------------------------------------------------- the project's views
//
// What the six views local dex draws ask their server for, answered from the
// documents `mirror_views` writes (src/dex/remote.py). The shapes are api.ts's
// own, so the components import nothing of theirs changed. The costs are the
// only real work here: the mirror carries raw usage rows and the task fields,
// and the aggregations the dashboard shows -- totals, the series per bucket
// and group, the lines, the coverage, the slice's tasks -- are built from
// them, on the same windows the server's SQL cuts.

/** The project the page is on, for the calls that do not carry one: a skill's
 *  doc is mirrored per project, though dex keeps its skills per workspace. */
let project = ''
export function setProject(slug: string) {
  project = slug
}

/** The chain's root behind a task id the costs mirrored: usage is recorded
 *  per attempt, and the page's task documents are keyed by the root. Ids it
 *  has not seen are their own. */
const roots = new Map<string, string>()
export function taskRootOf(id: string): string {
  return roots.get(id) ?? id
}

export async function listPackages(p: string): Promise<{ packages: PackageEntry[]; tags: TagCount[] }> {
  return packagesOf(p)
}

export async function listIdeas(p: string): Promise<{ log: string | null; ideas: PackageEntry[] }> {
  const got = await ideasOf(p)
  return { log: got.log, ideas: got.ideas }
}

export async function getLineage(p: string): Promise<TaskGraph> {
  return lineageOf(p)
}

/** The task graph: the days the window touches, merged -- the mirror keeps one
 *  document per UTC day, and a window straddling two of them takes both. */
export async function getTaskGraph(
  p: string, window?: { since: number; until: number }, lineage = true,
): Promise<TaskGraph> {
  const until = window?.until ?? Date.now() / 1000
  const since = window?.since ?? until - 86400
  const days = await graphDaysOf(p, since, until)
  const nodes = new Map<string, TaskGraph['nodes'][number]>()
  const edges = new Map<string, TaskGraph['edges'][number]>()
  for (const d of days) {
    for (const n of d.nodes) nodes.set(n.id, n)
    for (const e of d.edges) {
      if (!lineage && e.kind === 'lineage') continue
      edges.set(`${e.from}\u0000${e.to}\u0000${e.kind}`, e)
    }
  }
  return {
    project: p,
    nodes: [...nodes.values()],
    edges: [...edges.values()].filter((e) => nodes.has(e.from) && nodes.has(e.to)),
  }
}

export async function getTask(id: string): Promise<Task> {
  const doc = await taskDocOf(project, id)
  if (!doc) throw new Error('404 not found')
  return doc as unknown as Task
}

/** An idea's decision: published like the page's other actions, then waited
 *  on -- the dex that takes it writes the outcome to the task's document,
 *  within its poll. A refusal comes back as the error, not a silent no. */
export async function decideTodo(id: string, decision: 'approved' | 'rejected'): Promise<Task[]> {
  await decideTodoRemote(project, id, decision)
  const before = (await taskDocOf(project, id))?.todoDecision as TodoDecision | undefined
  for (let i = 0; i < 40; i++) {
    await new Promise((r) => setTimeout(r, 1500))
    const doc = await taskDocOf(project, id)
    const now = doc?.todoDecision as TodoDecision | undefined
    if (now?.at && (!before?.at || now.at.toMillis() !== before.at.toMillis())) {
      if (!now.ok) throw new Error(now.error || 'the decision was refused')
      return doc ? [doc as unknown as Task] : []
    }
  }
  throw new Error('dex has not answered yet; the badge will move on the next refresh')
}

/** Lineage links stay local (design/31): the mirrored graph cuts to the root's
 *  own attempts, so the page's lineage tab has nothing to draw. */
export async function getTaskLineage(taskId: string): Promise<LineageResponse> {
  return { taskId, incoming: [], outgoing: [] }
}

// ---- costs ------------------------------------------------------------------

const DAY_MS = 86_400_000
/** One period's length, as the server's intervals: a day, a week, thirty days,
 *  or a hundred years for "all". */
const SPANS: Record<string, number> = { day: DAY_MS, week: 7 * DAY_MS, month: 30 * DAY_MS, all: 36500 * DAY_MS }

const widthMs = (g: string) =>
  g === 'hour' ? 3_600_000 : g === 'week' ? 7 * DAY_MS : g === 'month' ? 30 * DAY_MS : DAY_MS

/** Bucket floors as Postgres' `date_trunc` does, in UTC -- what the mirrored
 *  hours are cut on. Weeks start on Monday, months on the first. */
function floorBucket(ms: number, g: string): number {
  const d = new Date(ms)
  d.setUTCMinutes(0, 0, 0)
  if (g === 'hour') return d.getTime()
  d.setUTCHours(0)
  if (g === 'week') d.setUTCDate(d.getUTCDate() - ((d.getUTCDay() + 6) % 7))
  if (g === 'month') d.setUTCDate(1)
  return d.getTime()
}

/** One page of a period, `offset` pages back, cut on bucket edges -- the
 *  server's `_window`, on the same clock. */
function windowMs(period: string, g: string, offset: number, now: number) {
  const span = SPANS[period] ?? SPANS.week
  const end = floorBucket(now, g) + widthMs(g) - span * offset
  return { start: floorBucket(end - span, g), end }
}

const bucketIso = (ms: number) => `${new Date(ms).toISOString().slice(0, 19)}Z`

/** What the dashboard's filters can split by, as the server's `_GROUPS` do. */
function seriesOf(row: UsageRow & { p: string }, group: string, tasks: Record<string, CostTaskInfo>): string {
  const t = tasks[row.t]
  switch (group) {
    case 'skill': return row.s || '(no skill)'
    case 'project': return row.p || 'none'
    case 'state': return t?.state || 'unknown'
    default: return t?.model || 'unknown'
  }
}

type Mirror = { rows: (UsageRow & { p: string })[]; tasks: Record<string, CostTaskInfo> }

/** Every row and task of the chosen projects, merged. */
async function merge(slugs: string[]): Promise<Mirror> {
  const got = await Promise.all(slugs.map(async (s) => ({ slug: s, data: await costsOf(s).catch(() => null) })))
  const tasks: Record<string, CostTaskInfo> = {}
  const rows: (UsageRow & { p: string })[] = []
  for (const { slug, data } of got) {
    if (!data) continue
    Object.assign(tasks, data.tasks)
    rows.push(...data.rows.map((r) => ({ ...r, p: slug })))
  }
  return { rows, tasks }
}

export async function getCosts(
  period = 'week', granularity = 'day', group = 'model', _projects: string[] = [], offset = 0,
): Promise<CostsResponse> {
  // The page is pinned to one project: the dashboard's filter is gone, and
  // whatever it passes, the mirror of the project on screen is what answers.
  const { rows, tasks } = await merge([project])
  const { start, end } = windowMs(period, granularity, offset, Date.now())
  const inWin = rows.filter((r) => r.h * 1000 >= start && r.h * 1000 < end)

  const sums = new Map<string, { bucket: number; series: string; cost: number; tasks: Set<string>; input: number; cacheRead: number; cacheWrite: number; output: number; thinking: number }>()
  for (const r of inWin) {
    const at = floorBucket(r.h * 1000, granularity)
    const key = `${at}|${seriesOf(r, group, tasks)}`
    let s = sums.get(key)
    if (!s) sums.set(key, s = { bucket: at, series: seriesOf(r, group, tasks), cost: 0, tasks: new Set(), input: 0, cacheRead: 0, cacheWrite: 0, output: 0, thinking: 0 })
    s.cost += r.c
    s.tasks.add(r.t)
    s.input += r.i
    s.cacheRead += r.cr
    s.cacheWrite += r.cw
    s.output += r.o
    s.thinking += r.th
  }
  const series: CostPoint[] = [...sums.values()]
    .sort((a, b) => a.bucket - b.bucket || a.series.localeCompare(b.series))
    .map((s) => ({
      bucket: bucketIso(s.bucket), series: s.series, cost: s.cost, tasks: s.tasks.size,
      input: s.input, cacheRead: s.cacheRead, cacheWrite: s.cacheWrite, output: s.output, thinking: s.thinking,
    }))

  // Lines: a task's whole total, under the skill it spent the most on, in the
  // bucket of the last time it did anything -- as `line_series` cuts them.
  const projOf = new Map<string, string>()
  for (const r of rows) if (!projOf.has(r.t)) projOf.set(r.t, r.p)
  const skillCost = new Map<string, Map<string, number>>()
  for (const r of rows) {
    let per = skillCost.get(r.t)
    if (!per) skillCost.set(r.t, per = new Map())
    per.set(r.s, (per.get(r.s) ?? 0) + r.c)
  }
  const lineSums = new Map<string, { bucket: number; series: string; code: number; assets: number }>()
  for (const [id, t] of Object.entries(tasks)) {
    if ((t.code ?? 0) + (t.asset ?? 0) <= 0) continue
    const when = Math.max(t.createdAt ?? 0, t.startedAt ?? 0, t.finishedAt ?? 0) * 1000
    if (!when) continue
    let top = ''
    let most = -1
    for (const [skill, cost] of skillCost.get(id) ?? []) {
      if (cost > most) { top = skill; most = cost }
    }
    const name = group === 'skill' ? (top || '(no skill)')
      : seriesOf({ t: id, h: 0, s: top, c: 0, i: 0, cr: 0, cw: 0, o: 0, th: 0, f: false, p: projOf.get(id) ?? '' }, group, tasks)
    const at = floorBucket(when, granularity)
    const key = `${at}|${name}`
    let s = lineSums.get(key)
    if (!s) lineSums.set(key, s = { bucket: at, series: name, code: 0, assets: 0 })
    s.code += t.code
    s.assets += t.asset
  }
  const lines = [...lineSums.values()]
    .sort((a, b) => a.bucket - b.bucket || a.series.localeCompare(b.series))
    .map((s) => ({ bucket: bucketIso(s.bucket), series: s.series, code: s.code, assets: s.assets }))

  // Totals over the whole window set, coverage over this page, the projects
  // and the first hour whatever the filter: as the server computes them.
  const now = Date.now()
  const total = (over: (r: UsageRow & { p: string }) => boolean) =>
    rows.filter(over).reduce((a, r) => a + r.c, 0)
  const coverage = {
    spend: total((r) => r.h * 1000 >= start && r.h * 1000 < end),
    with_tokens: inWin.filter((r) => r.o > 0).reduce((a, r) => a + r.c, 0),
    inferred: inWin.filter((r) => r.f).reduce((a, r) => a + r.c, 0),
  }
  const projectsWith = [...new Set(rows.filter((r) => r.c > 0).map((r) => r.p))].sort()
  const earliest = rows.length ? bucketIso(Math.min(...rows.map((r) => r.h)) * 1000) : null
  return {
    totals: {
      day: total((r) => r.h * 1000 > now - DAY_MS),
      week: total((r) => r.h * 1000 > now - 7 * DAY_MS),
      month: total((r) => r.h * 1000 > now - 30 * DAY_MS),
      all_time: total(() => true),
    },
    series, lines, coverage, projects: projectsWith, earliest,
    offset, period, granularity, group,
  }
}

export async function getCostTasks(
  slice: CostSlice, sort: string, page = 0, limit = 25,
): Promise<CostTasksResponse> {
  const { rows, tasks } = await merge([project])
  for (const [id, t] of Object.entries(tasks)) if (t.root) roots.set(id, t.root)
  const { start, end } = windowMs(slice.period, slice.granularity, slice.offset, Date.now())
  const at = slice.bucket ? Date.parse(slice.bucket.slice(0, 19) + 'Z') : null
  const picked = slice.series?.length ? new Set(slice.series) : null
  const lines = slice.source === 'lines'
  const page0 = Math.max(0, page)
  const size = Math.max(1, Math.min(limit, 100))

  if (lines) {
    // A task's lines land under the skill it spent the most on, in the bucket
    // of the last time it did anything.
    const projOf = new Map<string, string>()
    for (const r of rows) if (!projOf.has(r.t)) projOf.set(r.t, r.p)
    const skillCost = new Map<string, Map<string, number>>()
    for (const r of rows) {
      let per = skillCost.get(r.t)
      if (!per) skillCost.set(r.t, per = new Map())
      per.set(r.s, (per.get(r.s) ?? 0) + r.c)
    }
    const items: (CostTask & { when: number; name: string })[] = []
    for (const [id, t] of Object.entries(tasks)) {
      if ((t.code ?? 0) + (t.asset ?? 0) <= 0) continue
      const when = Math.max(t.createdAt ?? 0, t.startedAt ?? 0, t.finishedAt ?? 0) * 1000
      if (!when || when < start || when >= end) continue
      let top = ''
      let most = -1
      for (const [skill, cost] of skillCost.get(id) ?? []) {
        if (cost > most) { top = skill; most = cost }
      }
      const name = slice.group === 'skill' ? (top || '(no skill)')
        : seriesOf({ t: id, h: 0, s: top, c: 0, i: 0, cr: 0, cw: 0, o: 0, th: 0, f: false, p: projOf.get(id) ?? '' }, slice.group, tasks)
      if (at !== null && floorBucket(when, slice.granularity) !== at) continue
      if (picked && !picked.has(name)) continue
      const info = t
      items.push({
        id, title: info.title, slug: info.slug, project: projOf.get(id) ?? null,
        model: info.model, state: info.state as CostTask['state'], threadId: null,
        createdAt: info.createdAt, finishedAt: info.finishedAt, code: info.code, assets: info.asset,
        when, name,
      })
    }
    const order = sort === 'date'
      ? (a: (typeof items)[number], b: (typeof items)[number]) => (b.createdAt ?? 0) - (a.createdAt ?? 0)
      : (a: (typeof items)[number], b: (typeof items)[number]) =>
          (b.code ?? 0) + (b.assets ?? 0) - (a.code ?? 0) - (a.assets ?? 0)
    items.sort(order)
    return {
      tasks: items.slice(page0 * size, page0 * size + size).map(({ when: _w, name: _n, ...rest }) => rest),
      total: items.length,
      code: items.reduce((a, i) => a + i.code!, 0),
      assets: items.reduce((a, i) => a + i.assets!, 0),
      page: page0, limit: size, sort: sort === 'date' ? 'date' : 'lines', source: 'lines',
    }
  }

  const inWin = rows.filter((r) => r.h * 1000 >= start && r.h * 1000 < end)
  const per = new Map<string, { cost: number; input: number; cacheRead: number; cacheWrite: number; output: number; thinking: number; p: string; name: string }>()
  for (const r of inWin) {
    const name = seriesOf(r, slice.group, tasks)
    if (at !== null && floorBucket(r.h * 1000, slice.granularity) !== at) continue
    if (picked && !picked.has(name)) continue
    let s = per.get(r.t)
    if (!s) per.set(r.t, s = { cost: 0, input: 0, cacheRead: 0, cacheWrite: 0, output: 0, thinking: 0, p: r.p, name })
    s.cost += r.c
    s.input += r.i
    s.cacheRead += r.cr
    s.cacheWrite += r.cw
    s.output += r.o
    s.thinking += r.th
  }
  const items = [...per].map(([id, s]) => {
    const info = tasks[id]
    return {
      id, task: info,
      item: {
        id, title: info?.title ?? id, slug: info?.slug ?? '', project: s.p,
        model: info?.model ?? null, state: (info?.state ?? 'unknown') as CostTask['state'], threadId: null,
        createdAt: info?.createdAt ?? null, finishedAt: info?.finishedAt ?? null,
        cost: s.cost, tokens: s.input + s.cacheRead + s.cacheWrite + s.output,
        input: s.input, cacheRead: s.cacheRead, cacheWrite: s.cacheWrite, output: s.output, thinking: s.thinking,
      } as CostTask,
    }
  })
  const orders: Record<string, (a: (typeof items)[number], b: (typeof items)[number]) => number> = {
    cost: (a, b) => b.item.cost! - a.item.cost!,
    tokens: (a, b) => b.item.tokens! - a.item.tokens!,
    date: (a, b) => (b.item.createdAt ?? 0) - (a.item.createdAt ?? 0),
  }
  items.sort(orders[sort] ?? orders.cost)
  return {
    tasks: items.slice(page0 * size, page0 * size + size).map((i) => i.item),
    total: items.length,
    cost: items.reduce((a, i) => a + i.item.cost!, 0),
    tokens: items.reduce((a, i) => a + i.item.tokens!, 0),
    page: page0, limit: size,
    sort: sort in orders ? sort : 'cost', source: 'usage',
  }
}
