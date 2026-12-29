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
import type { AnimationInfo, AssetEntry, AssetResponse, LineageResponse, Task } from '../../../../../web/src/types'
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
 *  file whose upload changed, so an open viewer reloads it. */
export function setFiles(list: TaskFile[]) {
  const next = new Map(list.filter((f) => f.available).map((f) => [`${ROOT}/${f.path}`, f]))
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

/** A proposed todo's approval lives in dex, not here. */
export async function getTask(_id: string): Promise<Task> {
  throw new Error('not here')
}

/** Lineage links stay local (design/31): the mirrored graph cuts to the root's
 *  own attempts, so the page's lineage tab has nothing to draw. */
export async function getTaskLineage(taskId: string): Promise<LineageResponse> {
  return { taskId, incoming: [], outgoing: [] }
}

export async function decideTodo(_id: string, _decision: 'approved' | 'rejected'): Promise<Task[]> {
  throw new Error('not here')
}
