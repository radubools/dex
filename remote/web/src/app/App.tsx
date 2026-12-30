import { lazy, Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { AdminView } from './AdminView'
import { AssetView, FileGroups, WidgetSlideshow } from '../../../../web/src/components/Viewer'
import { FamilyGraph } from '../../../../web/src/components/FamilyGraph'
import { KnowledgeGraph, NodeDetail } from '../../../../web/src/components/KnowledgeGraph'
import { useSplit, useViewport } from '../../../../web/src/split'
import type { KgGraph, TaskGraph as DexGraph, TaskGraphNode } from '../../../../web/src/types'
import type { ViewerTarget } from '../../../../web/src/components/Viewer'
import { ROOT, setFiles, setProject, taskRootOf } from './viewers/api'
import type React from 'react'
import type { User } from 'firebase/auth'
import DOMPurify from 'dompurify'
import { marked } from 'marked'
import type { Profile } from '../firebase'
import {
  answer, decideTodoRemote, eventsOf, fetchFile, followUp, guideOf, ideasOf, myProjects, ontologyOf,
  packagesOf, served, signOutNow, skillsOf, stopTask, myRequests, skillDocOf, submit, subtaskEventsOf,
  subtaskOf, subtasksOf, taskDocOf, tasksOf, tasksPage, uploadAttachment, PAGE_SIZE,
  type Attachment, type GraphNode, type Project, type Question, type Request, type Subtask, type Task,
  type TaskEvent, type TaskFile, type TaskPage,
} from './data'
import { GuideView } from './GuideView'

// The views local dex draws, imported straight from its sources so the two
// never drift; their `../api` is answered from the mirrored documents
// (viewers/api.ts), as the viewers' is from the bucket.
const TaskGraph = lazy(() =>
  import('../../../../web/src/components/TaskGraph').then((m) => ({ default: m.TaskGraph })))
const LineageView = lazy(() =>
  import('../../../../web/src/components/LineageView').then((m) => ({ default: m.LineageView })))
const PackageLibrary = lazy(() =>
  import('../../../../web/src/components/PackageLibrary').then((m) => ({ default: m.PackageLibrary })))
const CostDashboard = lazy(() =>
  import('../../../../web/src/components/CostDashboard').then((m) => ({ default: m.CostDashboard })))

const ACTIVE = new Set(['queued', 'running', 'awaiting_input', 'paused', 'blocked', 'todo'])

const STATE_LABEL: Record<string, string> = {
  queued: 'queued', running: 'running', awaiting_input: 'waiting', paused: 'paused',
  blocked: 'blocked', todo: 'later', succeeded: 'done', failed: 'failed', cancelled: 'cancelled',
  archived: 'archived',
}

/** Run `fn` now and every `seconds` while the tab is visible. */
function usePoll(fn: () => Promise<void> | void, seconds: number, deps: unknown[]) {
  const saved = useRef(fn)
  saved.current = fn
  useEffect(() => {
    let stopped = false
    const run = () => { if (!stopped && document.visibilityState === 'visible') void saved.current() }
    run()
    const timer = setInterval(run, seconds * 1000)
    document.addEventListener('visibilitychange', run)
    return () => { stopped = true; clearInterval(timer); document.removeEventListener('visibilitychange', run) }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps)
}

function ago(ms: number | undefined): string {
  if (!ms) return ''
  const s = Math.max(0, Math.round((Date.now() - ms) / 1000))
  if (s < 60) return `${s}s ago`
  if (s < 3600) return `${Math.round(s / 60)} min ago`
  if (s < 86400) return `${Math.round(s / 3600)} h ago`
  return new Date(ms).toLocaleDateString()
}

function size(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 ** 2) return `${(bytes / 1024).toFixed(0)} KB`
  return `${(bytes / 1024 ** 2).toFixed(1)} MB`
}

/** The views in the side menu. The default is always Chat: the composer and
 *  the list of tasks, as they have always been. */
const VIEWS = [
  { key: 'chat', icon: '💬', label: 'Chat' },
  { key: 'kg', icon: '🧠', label: 'Knowledge graph' },
  { key: 'graph', icon: '🕸', label: 'Task graph' },
  { key: 'library', icon: '📚', label: 'Library' },
  { key: 'ideas', icon: '💡', label: 'Ideas' },
  { key: 'lineage', icon: '🧬', label: 'Lineage' },
  { key: 'guide', icon: '📖', label: 'Guide' },
  { key: 'costs', icon: '💰', label: 'Costs' },
  { key: 'admin', icon: '🛠️', label: 'Admin' },
] as const

type View = (typeof VIEWS)[number]['key']

/** Mounted by the shell once it has checked this person is authorised. */
export function App({ user, profile, pollSeconds }: { user: User; profile: Profile; pollSeconds: number }) {
  return <Signed user={user} profile={profile} pollSeconds={pollSeconds} />
}

/** The place the URL points at: a project, one of its views, and the item the
 *  right pane shows. Paths are shareable: opening one lands on the same
 *  place, and back and forward walk the places opened. */
type Item =
  | { kind: 'task'; id: string; subtaskId: string | null }
  | { kind: 'package'; slug: string; idea: boolean }
  | { kind: 'node'; id: string }
  | { kind: 'log' }

type Place = { project: string; view: View; item: Item | null }

const VIEW_KEYS = new Set<string>(VIEWS.map((v) => v.key))

/** The URL as a place: `/<project>/<view>`, and under a view the item's own
 *  segment (`/ml/library/<slug>`, `/ml/ideas/<slug>`, `/ml/ideas/log`,
 *  `/ml/kg/<entity>`); a segment that is not a view names an item under Chat
 *  (`/ml/task/<id>`, a subtask as `?sub=`). An unknown view is Chat. */
function parsePath(pathname: string, search: string): { project: string | null; view: View; item: Item | null } {
  const parts = pathname.split('/').filter(Boolean).map(decodeURIComponent)
  const named = VIEW_KEYS.has(parts[1] ?? '')
  const view = (named ? parts[1] : 'chat') as View
  const rest = named ? parts.slice(2) : parts.slice(1)
  const sub = new URLSearchParams(search).get('sub')
  let item: Item | null = null
  if (view === 'library' && rest[0]) item = { kind: 'package', slug: rest[0], idea: false }
  else if (view === 'ideas' && rest[0] === 'log') item = { kind: 'log' }
  else if (view === 'ideas' && rest[0]) item = { kind: 'package', slug: rest[0], idea: true }
  else if (view === 'kg' && rest[0]) item = { kind: 'node', id: rest[0] }
  else if (rest[0] === 'task' && rest[1]) item = { kind: 'task', id: rest[1], subtaskId: sub }
  return { project: parts[0] ?? null, view, item }
}

function pathOf(place: Place): string {
  const base = `/${encodeURIComponent(place.project)}/${place.view}`
  const i = place.item
  if (!i) return base
  if (i.kind === 'task') return `${base}/task/${encodeURIComponent(i.id)}${i.subtaskId ? `?sub=${encodeURIComponent(i.subtaskId)}` : ''}`
  // The item's own segment is the view's: a library package is `/<p>/library/<slug>`,
  // an idea `/<p>/ideas/<slug>`, a graph entity `/<p>/kg/<id>` -- the view already
  // names them, and the parser reads the slug right after it.
  if (i.kind === 'package') return `${base}/${encodeURIComponent(i.slug)}`
  if (i.kind === 'node') return `${base}/${encodeURIComponent(i.id)}`
  return `${base}/log`
}

function Signed({ user, profile, pollSeconds }: { user: User; profile: Profile; pollSeconds: number }) {
  const [projects, setProjects] = useState<Project[] | null>(null)
  const [error, setError] = useState('')
  const [place, setPlace] = useState<Place | null>(null)
  const navigate = useCallback((p: Place) => setPlace(p), [])

  usePoll(async () => {
    try {
      setProjects(await myProjects(profile))
      setError('')
    } catch (e) {
      setError(String((e as Error).message ?? e))
    }
  }, pollSeconds * 4, [user.uid])

  // The URL is the memory: it is resolved once the projects are known -- the
  // place it points at, or the remembered project's Chat for a bare root --
  // and walked with the page from then on.
  useEffect(() => {
    if (!projects || place) return
    const parsed = parsePath(location.pathname, location.search)
    const known = projects.find((p) => p.slug === parsed.project)
    let saved: Project | undefined
    try {
      saved = projects.find((p) => p.slug === localStorage.getItem('dex-remote-project'))
    } catch { /* private window */ }
    const project = known ?? saved ?? projects[0]
    const next: Place = { project: project?.slug ?? '', view: parsed.view, item: parsed.item }
    setPlace(next)
    history.replaceState(null, '', pathOf(next))
  }, [projects, place])

  useEffect(() => {
    if (!place) return
    const want = pathOf(place)
    if (location.pathname + location.search !== want) history.pushState(null, '', want)
    try { localStorage.setItem('dex-remote-project', place.project) } catch { /* fine */ }
  }, [place])

  useEffect(() => {
    const onPop = () => {
      const parsed = parsePath(location.pathname, location.search)
      setPlace((p) => {
        const slug = projects?.find((x) => x.slug === parsed.project)?.slug ?? p?.project ?? ''
        return { project: slug, view: parsed.view, item: parsed.item }
      })
    }
    window.addEventListener('popstate', onPop)
    return () => window.removeEventListener('popstate', onPop)
  }, [projects])

  const project = projects?.find((p) => p.slug === place?.project) ?? null

  // The views answered from the mirrored documents: the page tells them which
  // project it is on (a skill's doc is mirrored per project).
  useEffect(() => { if (project) setProject(project.slug) }, [project?.slug])

  return (
    <div className="shell">
      <header className="top">
        <span className="brand">dex</span>
        {/* Only the projects this person is authorised for (users/<email> in
            Firebase); the list, the tasks and every request follow the choice. */}
        {projects && projects.length > 0 && place && (
          <ProjectPick projects={projects} current={place.project}
            onSelect={(slug) => navigate({ project: slug, view: place.view, item: null })} />
        )}
        <span className="spacer" />
        <span className="muted small who">{user.email}</span>
        <button className="ghost small" onClick={() => signOutNow()}>Sign out</button>
      </header>
      {error && <p className="error banner">{error}</p>}
      {projects === null && !error && <div className="center muted">Loading your projects…</div>}
      {projects?.length === 0 && (
        <div className="center">
          <div className="card">
            <h2>No projects yet</h2>
            <p className="muted">
              You are authorised as <b>{user.email}</b>, but no project has been given to this account yet,
              or none is served by dex at the moment. Ask the operator.
            </p>
          </div>
        </div>
      )}
      {project && place && (
        <ProjectView key={project.slug} project={project} user={user} profile={profile} pollSeconds={pollSeconds}
          place={place} onNavigate={navigate}
        />
      )}
    </div>
  )
}

/** The header's project switcher, in the local app's picker's shape: the
 *  `Project:` label inside the trigger, the current project's name, a ▾ —
 *  and a dropdown of the projects this person is authorised for, the current
 *  one marked. No run dots and no new-project field: the page knows neither
 *  what runs nor may create — the operator grants the projects. */
function ProjectPick({ projects, current, onSelect }: {
  projects: Project[]
  current: string
  onSelect: (slug: string) => void
}) {
  const [open, setOpen] = useState(false)
  const box = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (!open) return
    const away = (e: PointerEvent) => {
      if (box.current && !box.current.contains(e.target as Node)) setOpen(false)
    }
    const key = (e: KeyboardEvent) => e.key === 'Escape' && setOpen(false)
    document.addEventListener('pointerdown', away)
    document.addEventListener('keydown', key)
    return () => {
      document.removeEventListener('pointerdown', away)
      document.removeEventListener('keydown', key)
    }
  }, [open])

  const selected = projects.find((p) => p.slug === current)
  return (
    <div className="project-pick" ref={box}>
      <button
        className="project-trigger"
        aria-expanded={open}
        aria-haspopup="dialog"
        title="Switch project"
        onClick={() => setOpen((v) => !v)}
      >
        <span className="project-label">Project:</span>
        <span className="project-current">{selected?.name ?? '…'}</span>
        <span aria-hidden="true">▾</span>
      </button>
      {open && (
        <div className="project-panel" role="dialog" aria-label="Projects">
          <div className="project-list">
            {projects.map((p) => (
              <button
                key={p.slug}
                className={`project-row ${p.slug === current ? 'on' : ''}`}
                onClick={() => { onSelect(p.slug); setOpen(false) }}
              >
                <span className="project-name">{p.name}</span>
                {p.description ? <span className="project-meta">{p.description}</span> : null}
              </button>
            ))}
          </div>
        </div>
      )}
    </div>
  )
}

function ProjectView({ project, user, profile, pollSeconds, place, onNavigate }: {
  project: Project; user: User; profile: Profile; pollSeconds: number
  place: Place; onNavigate: (p: Place) => void
}) {
  const { view } = place
  const item = place.item
  /** The Chat list, a page at a time: page 0 the newest, the rest walked
   *  back in time with cursors. Read pages are cached by number; `page` is
   *  the one showing. */
  const [pages, setPages] = useState<Record<number, TaskPage>>({})
  const [page, setPage] = useState(0)
  const [hasMore, setHasMore] = useState(true)
  const pagesRef = useRef(pages)
  pagesRef.current = pages
  const pageRef = useRef(page)
  pageRef.current = page
  const listRef = useRef<HTMLElement>(null)
  const [requests, setRequests] = useState<Request[]>([])
  /** Sent from this page and not yet seen by any dex. */
  const [sent, setSent] = useState<{ id: string; title: string; at: number }[]>([])
  const [error, setError] = useState('')
  /** Bumped on every poll, so the task graph refetches what changed. */
  const [graphChanges, setGraphChanges] = useState(0)
  /** Whether the project has ideation on: Ideas is in the menu only then. */
  const [hasIdeas, setHasIdeas] = useState(true)

  const newest = useRef<Task['updatedAt']>(undefined)
  const polls = useRef(0)
  /** Every task this page has ever seen: what the incremental poll brings
   *  back is "new" when it has never carried it — a task paged out is not
   *  new when it changes. */
  const seen = useRef<Set<string>>(new Set())

  /** The newest page, read fresh: the walk's root, and what a full reload
   *  replaces. The page being read is kept — its tasks do not move — and the
   *  rest dropped: new tasks at the top shift the older pages' boundaries. */
  const loadFirst = useCallback(async () => {
    const got = await tasksPage(project.slug)
    got.tasks.forEach((x) => seen.current.add(x.id))
    setPages((old) => {
      const keep = pageRef.current > 0 && old[pageRef.current] ? { [pageRef.current]: old[pageRef.current] } : {}
      return { 0: got, ...keep }
    })
    setHasMore(got.tasks.length === PAGE_SIZE)
  }, [project.slug])

  /** Walk to page `n`, reading the pages between what is cached and what is
   *  not: Firestore pages are cursors, so they are read in order. */
  const loadPage = useCallback(async (n: number) => {
    const map = { ...pagesRef.current }
    for (let i = 1; i <= n; i++) {
      if (map[i]) continue
      const prev = map[i - 1]
      if (!prev || !prev.cursor) { setHasMore(false); return }
      const got = await tasksPage(project.slug, prev.cursor)
      got.tasks.forEach((x) => seen.current.add(x.id))
      map[i] = got
      setHasMore(got.tasks.length === PAGE_SIZE)
    }
    setPages(map)
    setPage(n)
  }, [project.slug])

  useEffect(() => { void loadFirst() }, [loadFirst])
  useEffect(() => { listRef.current?.scrollTo({ top: 0 }) }, [page])

  const refresh = useCallback(async () => {
    try {
      // Changes only, after the first load; a full reload every 120 polls
      // (10 minutes) picks up anything the incremental reads missed.
      const full = !newest.current || polls.current++ % 120 === 0
      const [t, r] = await Promise.all([
        tasksOf(project.slug, full ? undefined : newest.current),
        sent.length || full ? myRequests(project.slug, user) : Promise.resolve(null),
      ])
      const fresh = t.filter((x) => !seen.current.has(x.id))
      for (const task of t) {
        seen.current.add(task.id)
        if (task.updatedAt && (!newest.current || task.updatedAt.toMillis() > newest.current.toMillis())) {
          newest.current = task.updatedAt
        }
      }
      setPages((old) => {
        const byId = new Map(t.map((x) => [x.id, x]))
        const next: Record<number, TaskPage> = {}
        for (const [k, p] of Object.entries(old)) {
          next[Number(k)] = { ...p, tasks: p.tasks.map((x) => byId.get(x.id) ?? x) }
        }
        // Tasks never carried are new: they belong to the newest page, which
        // holds at most PAGE_SIZE — what the trim pushes out belongs to the
        // page after it. The cached pages past the one showing are stale
        // against the shifted boundary: dropped, so the walk reads them again
        // from the new cursor.
        if (fresh.length && next[0]) {
          const trimmed = [...fresh, ...next[0].tasks]
            .sort((a, b) => (b.createdAt?.toMillis() ?? 0) - (a.createdAt?.toMillis() ?? 0))
            .slice(0, PAGE_SIZE)
          next[0] = {
            ...next[0], tasks: trimmed,
            cursor: trimmed.length ? trimmed[trimmed.length - 1].createdAt ?? null : null,
          }
          for (const k of Object.keys(next)) {
            const n = Number(k)
            if (n > 0 && n !== pageRef.current) delete next[n]
          }
        }
        return next
      })
      if (full) void loadFirst()
      if (r) {
        setRequests(r)
        setSent((s) => s.filter((x) => !r.some((q) => q.id === x.id)))
      }
      setError('')
      setGraphChanges((c) => c + 1)
    } catch (e) {
      setError(String((e as Error).message ?? e))
    }
  }, [project.slug, user, sent.length, loadFirst])
  usePoll(refresh, pollSeconds, [refresh])

  usePoll(async () => {
    try {
      const skills = await skillsOf(project.slug)
      setHasIdeas(skills.length === 0 || skills.some((s) => s.name === 'power'))
    } catch {
      setHasIdeas(true)   // a failed read must not hide the view
    }
  }, pollSeconds * 8, [project.slug])

  const machines = served(project)
  const rejected = requests.filter((r) => r.status === 'rejected')
  const { wide } = useViewport(900)
  const nav = useSplit({ key: 'remote-sidenav', defaultSize: 200, min: 150, max: 340, label: 'Menu width' })
  const taskPane = useSplit({ key: 'remote-taskpane', defaultSize: 430, min: 330, max: 760, after: true, label: 'Task width' })
  const views = VIEWS.filter((v) => (v.key !== 'ideas' || hasIdeas)
    && (v.key !== 'admin' || profile.role === 'admin'))
  /** The page showing, and every task read so far (the open task is looked
   *  up across the cached pages, not just the one on screen). */
  const current = pages[page]
  const allTasks = useMemo(() => Object.values(pages).flatMap((p) => p.tasks), [pages])

  /** A graph node's task, in the right pane: the chain's root, which is what
   *  its document is keyed by. A request or an entity has none. */
  const openNode = (node: TaskGraphNode) => {
    if (node.kind !== 'task') return
    onNavigate({ ...place, item: { kind: 'task', id: node.chain || node.id, subtaskId: null } })
  }

  /** A library row or an idea, in the right pane: its documents are read from
   *  the task that made them (a package) or the mirror's own upload (an idea). */
  const openTarget = (target: ViewerTarget) => {
    if (target.kind === 'source') return   // sources live in dex, not here
    if (target.kind === 'asset' && /IDEAS\.md$/.test(target.path)) {
      onNavigate({ ...place, item: { kind: 'log' } })
      return
    }
    if (target.kind !== 'package') return
    const slug = target.path.split('/').pop() ?? ''
    onNavigate({ ...place, item: { kind: 'package', slug, idea: target.path.startsWith('ideas/') } })
  }

  const loading = <p className="muted" style={{ padding: 16 }}>Loading…</p>

  return (
    <div className={`panes ${wide ? 'wide' : ''}`}>
      <nav className="sidenav" style={wide ? { width: nav.size } : undefined} aria-label="Views">
        {views.map((v) => (
          <button key={v.key} type="button" className={`navbtn ${view === v.key ? 'on' : ''}`}
            onClick={() => onNavigate({ project: project.slug, view: v.key, item: null })} title={v.label}>
            <span className="nav-ico" aria-hidden="true">{v.icon}</span>
            <span className="nav-label">{v.label}</span>
          </button>
        ))}
      </nav>
      {wide && <div className="split-handle" {...nav.handle} />}
      <main className="master">
        {view === 'chat' && (
          <section className="list" ref={listRef}>
            <div className="served small">
              <span className={`dot ${machines ? 'on' : ''}`} />
              {machines ? <>Served by {machines}</> : <>dex isn't polling this project right now; requests wait in the queue for up to 7 days.</>}
            </div>
            {project.description && <p className="muted small">{project.description}</p>}
            <Composer key={project.slug} project={project} user={user} onSent={(id, title) => { setSent((s) => [{ id, title, at: Date.now() }, ...s]); void refresh() }} />
            {error && <p className="error small">{error}</p>}
            <ul className="tasks">
              {sent.map((s) => (
                <li key={s.id} className="task pending">
                  <div className="task-title">{s.title || 'Untitled'}</div>
                  <div className="task-meta small muted"><span className="chip">sent</span> waiting for dex to pick it up · {ago(s.at)}</div>
                </li>
              ))}
              {rejected.map((r) => (
                <li key={r.id} className="task rejected">
                  <div className="task-title">{r.title || 'Untitled'}</div>
                  <div className="task-meta small"><span className="chip failed">refused</span> <span className="muted">{r.reason}</span></div>
                </li>
              ))}
              {current?.tasks.map((t) => (
                <li key={t.id} className={`task ${item?.kind === 'task' && item.id === t.id ? 'on' : ''}`}>
                  <button className="task-btn" onClick={() => onNavigate({
                    ...place,
                    item: item?.kind === 'task' && item.id === t.id ? null : { kind: 'task', id: t.id, subtaskId: null },
                  })}>
                    <div className="task-title">{t.title}</div>
                    <div className="task-meta small muted">
                      <span className={`chip ${t.state}`}>{STATE_LABEL[t.state] ?? t.state}</span>
                      {ACTIVE.has(t.state) && t.activity ? <span className="activity">{t.activity}</span> : null}
                      <span>{(t.createdBy || t.email || '').split('@')[0]} · {ago(t.createdAt?.toMillis())}</span>
                      {t.files?.length ? <span>{t.files.length} file{t.files.length === 1 ? '' : 's'}</span> : null}
                    </div>
                  </button>
                </li>
              ))}
              {!current && <li className="muted small empty">Loading…</li>}
              {current && current.tasks.length === 0 && sent.length === 0 && page === 0 && (
                <li className="muted small empty">No tasks yet. Describe one above.</li>
              )}
            </ul>
            {/* The list is a page at a time, newest first: "Older" walks the
                cursor back through time, "Newer" returns to the live head. */}
            <div className="pager small">
              <button className="ghost small" disabled={page === 0}
                onClick={() => void loadPage(page - 1)}>‹ Newer</button>
              <span className="muted">Page {page + 1}</span>
              <button className="ghost small" disabled={!hasMore}
                onClick={() => void loadPage(page + 1)}>Older ›</button>
            </div>
          </section>
        )}
        {view === 'library' && (
          <Suspense fallback={loading}>
            <div className="dex-viewer master-view">
              <PackageLibrary project={project.slug} side="assets" onOpen={openTarget}
                openPath={item?.kind === 'package' && !item.idea ? `${project.slug}/${item.slug}` : undefined} />
            </div>
          </Suspense>
        )}
        {view === 'ideas' && (
          <Suspense fallback={loading}>
            <div className="dex-viewer master-view">
              <PackageLibrary project={project.slug} side="ideas" onOpen={openTarget}
                openPath={item?.kind === 'package' && item.idea ? `ideas/${project.slug}/${item.slug}` : undefined} />
            </div>
          </Suspense>
        )}
        {view === 'graph' && (
          <Suspense fallback={loading}>
            <div className="dex-viewer master-view">
              <TaskGraph project={project.slug} changes={graphChanges}
                activeTaskId={item?.kind === 'task' ? item.id : null}
                onOpenTask={openNode} />
            </div>
          </Suspense>
        )}
        {view === 'lineage' && (
          <Suspense fallback={loading}>
            <div className="dex-viewer master-view">
              <LineageView project={project.slug} onOpenTask={openNode} />
            </div>
          </Suspense>
        )}
        {view === 'costs' && (
          <Suspense fallback={loading}>
            <div className="dex-viewer master-view">
              {/* A top-level master view, like the ones in the side menu: no
                  overlay chrome — no ‹ bar to navigate back from, no dialog
                  role (hence no onClose). */}
              <CostDashboard
                pinned={[project.slug]}
                onOpenTask={(id) => onNavigate({ ...place, item: { kind: 'task', id: taskRootOf(id), subtaskId: null } })} />
            </div>
          </Suspense>
        )}
        {view === 'guide' && <GuideView project={project.slug} pollSeconds={pollSeconds * 4}
          admin={profile.role === 'admin'} />}
        {view === 'admin' && profile.role === 'admin' && (
          <div className="dex-viewer master-view">
            <AdminView project={project} pollSeconds={pollSeconds} />
          </div>
        )}
        {view === 'kg' && (
          <div className="dex-viewer master-view">
            <KnowledgeGraph project={project.slug} load={loadOntology} refreshMs={pollSeconds * 1000}
              selected={item?.kind === 'node' ? item.id : null}
              onSelect={(id) => onNavigate({ ...place, item: id ? { kind: 'node', id } : null })} />
          </div>
        )}
      </main>
      {wide && item && <div className="split-handle end" {...taskPane.handle} />}
      {/* The pane exists to hold what is selected: with nothing selected it is
          not rendered at all, and the view takes the width back — an empty
          pane beside a full view is a border and a guess. */}
      {item && (
        <aside className="taskpane open" style={wide ? { width: taskPane.size } : undefined} aria-label="Detail">
          {item.kind === 'task' ? (
            <TaskPane project={project.slug} id={item.id} subtaskId={item.subtaskId}
              listed={allTasks.find((t) => t.id === taskRootOf(item.id))} pollSeconds={pollSeconds}
              onSubtask={(chain) => onNavigate({ ...place, item: { ...item, subtaskId: chain } })}
              onClose={() => onNavigate({ ...place, item: null })} />
          ) : item.kind === 'package' ? (
            <PkgDetail project={project.slug} slug={item.slug} idea={item.idea}
              onClose={() => onNavigate({ ...place, item: null })}
              onOpenTask={(id) => onNavigate({ ...place, item: { kind: 'task', id: taskRootOf(id), subtaskId: null } })}
              pollSeconds={pollSeconds} />
          ) : item.kind === 'node' ? (
            <KgDetail project={project.slug} nodeId={item.id}
              onClose={() => onNavigate({ ...place, item: null })} pollSeconds={pollSeconds} />
          ) : (
            <LogDetail project={project.slug} onClose={() => onNavigate({ ...place, item: null })} pollSeconds={pollSeconds} />
          )}
        </aside>
      )}
    </div>
  )
}

/** The right pane's task: the listed document when the list carries it, else
 *  the task's own (a graph node can name a task the list's hundred no longer
 *  hold), and what to say until it has been mirrored. An id the costs know is
 *  an attempt's: the chain's root is what the document is keyed by. */
function TaskPane({ project, id, subtaskId, listed, pollSeconds, onSubtask, onClose }: {
  project: string; id: string; subtaskId: string | null; listed: Task | undefined
  pollSeconds: number; onSubtask: (chain: string | null) => void; onClose: () => void
}) {
  const key = taskRootOf(id)
  const [fetched, setFetched] = useState<Task | null | undefined>(undefined)
  useEffect(() => setFetched(undefined), [key])
  usePoll(async () => {
    // The listed page keeps the open task live by itself; a task no page
    // carries (an older one, paged past or not mirrored yet) is polled here.
    if (listed) return
    try {
      setFetched(await taskDocOf(project, key))
    } catch {
      setFetched(null)
    }
  }, pollSeconds, [project, key, listed, fetched])
  const task = listed ?? fetched
  if (!task) {
    return (
      <div className="taskpane-empty">
        <p className="muted small">
          {fetched === null
            ? 'That task has not been mirrored yet; it appears here once dex has.'
            : 'Loading…'}
        </p>
      </div>
    )
  }
  return (
    <TaskView key={task.id} task={task} pollSeconds={pollSeconds} onClose={onClose}
      subtaskId={subtaskId} onSubtask={onSubtask} />
  )
}

/** A library package or an idea's documents in the right pane: its files in
 *  dex's own viewer (under their own root, so an open task's files are not
 *  disturbed), and — for an idea — the decision. The name is the entry's own,
 *  which is what the list row shows too. */
function PkgDetail({ project, slug, idea, onClose, onOpenTask, pollSeconds }: {
  project: string; slug: string; idea: boolean
  onClose: () => void; onOpenTask: (id: string) => void; pollSeconds: number
}) {
  const root = idea ? 'idea' : 'lib'
  const [files, setFilesList] = useState<TaskFile[] | null>(null)
  const [taskId, setTaskId] = useState<string | null>(null)
  const [title, setTitle] = useState(slug)
  const [tab, setTab] = useState<'preview' | 'files'>('files')
  usePoll(async () => {
    try {
      if (idea) {
        const entry = (await ideasOf(project)).ideas.find((i) => i.slug === slug)
        setTaskId(entry?.taskId ?? null)
        if (entry?.displayName) setTitle(entry.displayName)
        setFilesList(((entry as { uploads?: TaskFile[] } | undefined)?.uploads ?? []) as TaskFile[])
      } else {
        const entry = (await packagesOf(project)).packages.find((p) => p.slug === slug)
        setTaskId(entry?.taskId ?? null)
        if (entry?.displayName) setTitle(entry.displayName)
        const doc = entry?.taskId ? await taskDocOf(project, entry.taskId) : null
        setFilesList((doc?.files ?? []) as TaskFile[])
      }
    } catch { /* the pane keeps what it has; the poll tries again */ }
  }, pollSeconds, [project, slug, idea])
  useLayoutEffect(() => {
    if (files) setFiles(files, root)
    return () => { setFiles([], root) }
  }, [files, root])
  const previewable = (files ?? []).some((f) => f.available && (EXPLANATION.test(f.path) || f.widget))
  useEffect(() => setTab(previewable ? 'preview' : 'files'), [previewable])
  return (
    <section className="detail pkg-detail" aria-label={title}>
      <header className="detail-bar">
        <span className="detail-title" title={title}>{title}</span>
        {taskId && <button className="ghost small" onClick={() => onOpenTask(taskId)}>Open the task</button>}
        <button className="ghost" onClick={onClose} aria-label="Close">✕</button>
      </header>
      {idea && taskId && <IdeaDecision slug={project} taskId={taskId} pollSeconds={pollSeconds} />}
      {previewable && (
        <nav className="detail-tabs" role="tablist">
          <button role="tab" aria-selected={tab === 'preview'} className={tab === 'preview' ? 'on' : ''}
            onClick={() => setTab('preview')}>Preview</button>
          <button role="tab" aria-selected={tab === 'files'} className={tab === 'files' ? 'on' : ''}
            onClick={() => setTab('files')}>Files{files?.length ? ` (${files.length})` : ''}</button>
        </nav>
      )}
      <div className="detail-pane">
        {files === null ? <p className="muted small" style={{ padding: 12 }}>Loading…</p>
          : tab === 'preview' && previewable ? <Preview files={files} root={root} />
            : <FileBrowser files={files} root={root} />}
      </div>
    </section>
  )
}

/** A knowledge-graph entity in the right pane: the same detail card the graph
 *  draws beside itself, from the mirrored graph. */
function KgDetail({ project, nodeId, onClose, pollSeconds }: {
  project: string; nodeId: string; onClose: () => void; pollSeconds: number
}) {
  const [graph, setGraph] = useState<KgGraph | null>(null)
  usePoll(async () => {
    try {
      setGraph(await ontologyOf(project))
    } catch { /* keep what we have */ }
  }, pollSeconds * 4, [project])
  const node = graph?.nodes.find((n) => n.id === nodeId)
  return (
    <div className="dex-viewer kg-detail-pane">
      {graph && node ? <NodeDetail node={node} graph={graph} onClose={onClose} />
        : <p className="muted small" style={{ padding: 12 }}>Loading…</p>}
    </div>
  )
}

/** The ideas log in the right pane: the mirrored text, rendered. */
function LogDetail({ project, onClose, pollSeconds }: {
  project: string; onClose: () => void; pollSeconds: number
}) {
  const [text, setText] = useState<string | null>(null)
  usePoll(async () => {
    try {
      setText((await ideasOf(project)).logText)
    } catch { /* keep what we have */ }
  }, pollSeconds * 4, [project])
  return (
    <section className="detail log-detail" aria-label="Ideas log">
      <header className="detail-bar">
        <span className="detail-title">Ideas log</span>
        <button className="ghost" onClick={onClose} aria-label="Close">✕</button>
      </header>
      <div className="detail-pane">
        {text === null ? <p className="muted small" style={{ padding: 12 }}>Loading…</p>
          : (
            <div className="detail-body">
              <div className="said-text prose"
                dangerouslySetInnerHTML={{ __html: DOMPurify.sanitize(marked.parse(text, { async: false }) as string) }} />
            </div>
          )}
      </div>
    </section>
  )
}

/** An idea's decision, as local dex's own is: the badge, the two buttons, and
 *  the refusal if dex says no. The decision is published like any other
 *  action; the outcome arrives in the task document, and the next poll shows
 *  the badge moved -- or why it could not. */
function IdeaDecision({ slug, taskId, pollSeconds }: { slug: string; taskId: string; pollSeconds: number }) {
  const [doc, setDoc] = useState<Task | null | undefined>(undefined)
  const [busy, setBusy] = useState('')
  usePoll(async () => {
    try {
      setDoc(await taskDocOf(slug, taskId))
    } catch { /* keep what we have */ }
  }, pollSeconds, [slug, taskId])
  const decide = async (decision: 'approved' | 'rejected') => {
    setBusy(decision)
    try {
      await decideTodoRemote(slug, taskId, decision)
      setDoc(await taskDocOf(slug, taskId))
    } catch { /* the poll carries the outcome or the refusal */ }
    finally { setBusy('') }
  }
  if (doc === undefined) return <div className="decision muted small">Loading the proposal…</div>
  if (doc === null) return <div className="decision muted small">The proposal's task has not been mirrored yet.</div>
  if (!doc.proposed || doc.state !== 'todo') {
    return (
      <div className="decision muted small">
        {doc.state === 'todo' ? 'Not a proposal — nothing to decide.' : 'This proposal has started; a decision closes before it runs.'}
      </div>
    )
  }
  const decision = doc.todoDecision
  return (
    <div className="decision">
      <span className={`chip ${doc.approval === 'approved' ? 'succeeded' : doc.approval === 'rejected' ? 'failed' : 'queued'}`}>
        {doc.approval === 'approved' ? 'approved' : doc.approval === 'rejected' ? 'rejected' : 'needs a decision'}
      </span>
      <button className="ghost small" disabled={!!busy} onClick={() => decide('approved')}>
        ✓ Approve{busy === 'approved' ? '…' : ''}
      </button>
      <button className="ghost small" disabled={!!busy} onClick={() => decide('rejected')}>
        ✕ Reject{busy === 'rejected' ? '…' : ''}
      </button>
      {decision && !decision.ok && <span className="error small">{decision.error}</span>}
      {decision?.ok && decision.by && (
        <span className="muted small">{decision.decision} by {decision.by.split('@')[0]}</span>
      )}
    </div>
  )
}

/** The Knowledge graph view's loader on the page: the copy local dex mirrors
 *  to `projects/<slug>/ontology/graph`, until when the empty graph it says so. */
const loadOntology = async (slug: string): Promise<KgGraph> => {
  const got = await ontologyOf(slug)
  return got ?? {
    project: slug, nodes: [], edges: [],
    message: 'No knowledge graph mirrored yet — it appears once dex has written to the project’s graph.',
  }
}

/** A file picked in the composer: uploaded at once, sent by id. */
type Picked = { key: number; file: File; fraction: number; attachment?: Attachment; error?: string }

let pickedKeys = 0

/** A message with attachments: files upload to the bucket as soon as they
 *  are picked or dropped, and Send waits for them. The new-task composer and
 *  a task's follow-up box are both this. */
/** A message's text, kept in this browser until it is sent: a refresh or a
 *  closed tab must not take a long message with it. Keyed by what the draft
 *  is a draft of — a project's new task, or one task's follow-up. */
const DRAFT_PREFIX = 'dex-remote-draft:'

function readDraft(key: string): string {
  try { return localStorage.getItem(DRAFT_PREFIX + key) ?? '' } catch { return '' }
}

function writeDraft(key: string, text: string) {
  try {
    if (text) localStorage.setItem(DRAFT_PREFIX + key, text)
    else localStorage.removeItem(DRAFT_PREFIX + key)
  } catch { /* a private window: the draft lasts until the refresh */ }
}

function MessageBox({ slug, placeholder, rows = 4, className = '', chat = false, extra, draftKey, onSend }: {
  slug: string
  placeholder: string
  rows?: number
  className?: string
  /** One line that grows as it is typed into, icons for Attach and Send, and
   *  Enter sends (Shift+Enter, or Enter on a touch keyboard, is a new line). */
  chat?: boolean
  /** More buttons after Send, in a chat line. */
  extra?: React.ReactNode
  /** Where unsent text is kept in this browser (see `DRAFT_PREFIX`). */
  draftKey: string
  onSend: (text: string, attachments: Attachment[]) => Promise<void>
}) {
  const [text, setText] = useState(() => readDraft(draftKey))
  const type = (value: string) => { setText(value); writeDraft(draftKey, value) }
  const [picked, setPicked] = useState<Picked[]>([])
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const input = useRef<HTMLInputElement>(null)
  const area = useRef<HTMLTextAreaElement>(null)
  // A chat line grows with what is typed, up to a few lines, then scrolls.
  useLayoutEffect(() => {
    const el = area.current
    if (!chat || !el) return
    el.style.height = 'auto'
    el.style.height = `${Math.min(el.scrollHeight, 160)}px`
  }, [chat, text])

  const patch = (key: number, change: Partial<Picked>) =>
    setPicked((all) => all.map((p) => (p.key === key ? { ...p, ...change } : p)))

  const upload = (item: Picked) => {
    patch(item.key, { error: undefined, fraction: 0 })
    uploadAttachment(slug, item.file, (fraction) => patch(item.key, { fraction }))
      .then((attachment) => patch(item.key, { attachment, fraction: 1 }))
      .catch((e) => patch(item.key, { error: String((e as Error).message ?? e) }))
  }

  const add = (files: File[]) => {
    const room = Math.max(0, 20 - picked.length)
    const items = files.slice(0, room).map((file) => ({ key: ++pickedKeys, file, fraction: 0 }))
    setPicked((all) => [...all, ...items])
    items.forEach(upload)
  }

  const pending = picked.some((p) => !p.attachment)
  const send = async () => {
    if (!text.trim() || busy || pending) return
    setError('')
    setBusy('Sending')
    try {
      await onSend(text.trim(), picked.map((p) => p.attachment!))
      type(''); setPicked([])
    } catch (e) {
      setError(String((e as Error).message ?? e))
    } finally {
      setBusy('')
    }
  }

  const drop = {
    onDragOver: (e: React.DragEvent) => { if (e.dataTransfer.types.includes('Files')) e.preventDefault() },
    onDrop: (e: React.DragEvent) => { if (e.dataTransfer.files.length) { e.preventDefault(); add(Array.from(e.dataTransfer.files)) } },
  }
  const fileInput = (
    <input ref={input} type="file" multiple hidden onChange={(e) => {
      add(Array.from(e.target.files ?? [])); e.target.value = ''
    }} />
  )
  if (chat) {
    const touch = typeof matchMedia === 'function' && matchMedia('(pointer: coarse)').matches
    return (
      <div className={`chat-box ${className}`} {...drop}>
        {picked.length > 0 && (
          <ul className="attached small">
            {picked.map((p) => (
                <li key={p.key}>
                  <span className="name">{p.file.name}</span> <span className="muted">{size(p.file.size)}</span>
                  {p.error ? (
                    <>
                        <span className="error">{p.error}</span>
                        <button className="ghost small" onClick={() => upload(p)}>Retry</button>
                    </>
                  ) : p.attachment ? (
                    <span className="muted" title={p.attachment.id}>uploaded</span>
                  ) : (
                    <span className="muted">{p.fraction > 0 ? `uploading ${Math.round(p.fraction * 100)}%` : 'preparing…'}</span>
                  )}
                  <button className="ghost small" onClick={() => setPicked((all) => all.filter((q) => q.key !== p.key))}
                    aria-label={`Remove ${p.file.name}`}>✕</button>
                </li>
            ))}
          </ul>
        )}
        <div className="chat-row">
          {fileInput}
          <button className="ghost icon" onClick={() => input.current?.click()} disabled={!!busy || picked.length >= 20}
            aria-label="Attach files" title="Attach files">
            <svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true" fill="none" stroke="currentColor"
              strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
              <path d="m21 11-8.5 8.5a5 5 0 0 1-7-7L14 4a3.5 3.5 0 0 1 5 5l-8.5 8.5a2 2 0 0 1-3-3L15 7" />
            </svg>
          </button>
          <textarea ref={area} className="chat-input" placeholder={placeholder} value={text} maxLength={20000} rows={1}
            onChange={(e) => type(e.target.value)}
            onKeyDown={(e) => {
              if (e.key !== 'Enter' || e.nativeEvent.isComposing) return
              if (e.metaKey || e.ctrlKey || (!e.shiftKey && !touch)) { e.preventDefault(); void send() }
            }} />
          <button className="primary icon" onClick={() => void send()} disabled={!text.trim() || !!busy || pending}
            aria-label="Send" title={pending ? 'Waiting for uploads' : 'Send'}>
            <svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true" fill="none" stroke="currentColor"
              strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round">
              <path d="M12 19V5" /><path d="m5 12 7-7 7 7" />
            </svg>
          </button>
          {extra}
        </div>
        {busy && <p className="muted small">{busy}…</p>}
        {error && <p className="error small">{error}</p>}
      </div>
    )
  }

  return (
    <div className={`composer card ${className}`}
      onDragOver={(e) => { if (e.dataTransfer.types.includes('Files')) e.preventDefault() }}
      onDrop={(e) => { if (e.dataTransfer.files.length) { e.preventDefault(); add(Array.from(e.dataTransfer.files)) } }}>
      <textarea placeholder={placeholder} value={text} maxLength={20000}
        rows={rows} onChange={(e) => type(e.target.value)}
        onKeyDown={(e) => { if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) void send() }} />
      {picked.length > 0 && (
        <ul className="attached small">
          {picked.map((p) => (
            <li key={p.key}>
              <span className="name">{p.file.name}</span> <span className="muted">{size(p.file.size)}</span>
              {p.error ? (
                <>
                  <span className="error">{p.error}</span>
                  <button className="ghost small" onClick={() => upload(p)}>Retry</button>
                </>
              ) : p.attachment ? (
                <span className="muted" title={p.attachment.id}>uploaded</span>
              ) : (
                <span className="muted">{p.fraction > 0 ? `uploading ${Math.round(p.fraction * 100)}%` : 'preparing…'}</span>
              )}
              <button className="ghost small" onClick={() => setPicked((all) => all.filter((q) => q.key !== p.key))}
                aria-label={`Remove ${p.file.name}`}>✕</button>
            </li>
          ))}
        </ul>
      )}
      <div className="composer-row">
        <input ref={input} type="file" multiple hidden onChange={(e) => {
          add(Array.from(e.target.files ?? [])); e.target.value = ''
        }} />
        <button className="ghost" onClick={() => input.current?.click()} disabled={!!busy || picked.length >= 20}>Attach</button>
        <span className="spacer" />
        {busy && <span className="muted small">{busy}…</span>}
        {!busy && pending && <span className="muted small">Waiting for uploads…</span>}
        <button className="primary" onClick={() => void send()} disabled={!text.trim() || !!busy || pending}>Send</button>
      </div>
      {error && <p className="error small">{error}</p>}
    </div>
  )
}

function Composer({ project, onSent }: { project: Project; user: User; onSent: (id: string, title: string) => void }) {
  return (
    <MessageBox
      slug={project.slug}
      draftKey={`new:${project.slug}`}
      placeholder={`What should dex do in ${project.name}?`}
      onSend={async (text, attachments) => {
        // No title: dex names the task from the request, as it does locally.
        const id = await submit(project.slug, '', text, attachments)
        onSent(id, text.split('\n')[0].slice(0, 80))
      }}
    />
  )
}

/** What an action goes to: the root task as listed, and for a task under it
 *  its chain id (data.ts sends it as `subtaskId`); `state` is that task's. */
type Target = { project: string; taskId: string; subtaskId: string | null; state: string }

/** Stops the task (every unfinished attempt), like dex's own Stop: asks
 *  first, then publishes {kind: stop, taskId[, subtaskId]} for the dex that runs it. */
function StopButton({ task }: { task: Target }) {
  const [stopping, setStopping] = useState(false)
  const [error, setError] = useState('')
  const running = ACTIVE.has(task.state)
  useEffect(() => { if (!running) setStopping(false) }, [running])
  const stop = async () => {
    if (!window.confirm('Stop this task? dex cancels what it is doing.')) return
    setError('')
    setStopping(true)
    try {
      await stopTask(task.project, task.taskId, task.subtaskId)
    } catch (e) {
      setStopping(false)
      setError(String((e as Error).message ?? e))
      window.alert(`Could not send the stop: ${String((e as Error).message ?? e)}`)
    }
  }
  return (
    <button className="ghost icon stop" onClick={() => void stop()} disabled={!running || stopping}
      aria-label={stopping ? 'Stopping' : 'Stop the task'}
      title={error || (stopping ? 'Stopping… (once its dex takes it)' : running ? 'Stop the task' : 'Not running')}>
      <svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true">
        <rect x="6" y="6" width="12" height="12" rx="2" fill="currentColor" />
      </svg>
    </button>
  )
}

/** More to say to a task, from the chat line under all three tabs: to its run
 *  now if it is running, or as its next attempt if it has finished
 *  (src/dex/remote.py `followup`). */
function FollowUp({ task }: { task: Target }) {
  const [sent, setSent] = useState(false)
  useEffect(() => {
    if (!sent) return
    const t = setTimeout(() => setSent(false), 8000)
    return () => clearTimeout(t)
  }, [sent])
  const running = ACTIVE.has(task.state)
  return (
    <footer className="follow-up">
      {sent && <p className="muted small">Sent. It shows in Activity once dex takes it (within about 15 s).</p>}
      <MessageBox
        chat
        slug={task.project}
        draftKey={`task:${task.project}:${task.taskId}${task.subtaskId ? `:${task.subtaskId}` : ''}`}
        extra={<StopButton task={task} />}
        placeholder={running ? 'Add to what dex is doing…' : 'Ask a follow-up…'}
        onSend={async (text, attachments) => {
          await followUp(task.project, task.taskId, text, attachments, task.subtaskId)
          setSent(true)
        }}
      />
    </footer>
  )
}

/**
 * Keeps a scroll container pinned to its bottom while the reader is there:
 * new content (steps, a question, the summary) scrolls into view. Scrolling up
 * away from the very bottom stops it; scrolling back to the very bottom starts
 * it again. `active` is false while the container is hidden behind another tab.
 */
function useStickToBottom(active: boolean) {
  const box = useRef<HTMLDivElement>(null)
  const content = useRef<HTMLDivElement>(null)
  const stuck = useRef(true)
  const toBottom = useCallback(() => {
    const el = box.current
    if (el && stuck.current) el.scrollTop = el.scrollHeight
  }, [])
  const onScroll = useCallback(() => {
    const el = box.current
    if (!el || !el.clientHeight) return // hidden: no position to judge
    stuck.current = el.scrollHeight - el.scrollTop - el.clientHeight <= 2
  }, [])
  useLayoutEffect(() => {
    if (!active) return
    toBottom()
    const watched = content.current
    if (!watched) return
    const observer = new ResizeObserver(toBottom)
    observer.observe(watched)
    return () => observer.disconnect()
  }, [active, toBottom])
  return { box, content, onScroll }
}

/** Whether a root has tasks under it to show: a graph with more than its own
 *  attempts, or mirrored subtasks. */
const hasSubtasks = (task: Task) =>
  !!task.graph?.nodes.some((n) => n.chain !== task.id) || (task.subtasks?.length ?? 0) > 0

const NO_FILES: TaskFile[] = []

const waiting = (n: GraphNode) => n.question || n.state === 'awaiting_input'

/** Each chain's latest attempt in a root's graph. */
function latestByChain(nodes: GraphNode[]): Map<string, GraphNode> {
  const out = new Map<string, GraphNode>()
  for (const n of nodes) {
    const seen = out.get(n.chain)
    if (!seen || n.attempt > seen.attempt || (n.attempt === seen.attempt && (n.createdAt ?? 0) > (seen.createdAt ?? 0))) {
      out.set(n.chain, n)
    }
  }
  return out
}

/**
 * One task: a root as listed, or (with `subtaskId`) a task under it, opened
 * from the Subtasks tab's graph. A subtask has the same Activity, Files,
 * follow-up and Stop as a root, all sent with its `subtaskId`; the breadcrumb
 * (or the root's box in the graph) goes back to the root.
 */
function TaskView({ task, subtaskId, onSubtask, pollSeconds, onClose }: {
  task: Task
  subtaskId: string | null
  onSubtask: (chain: string | null) => void
  pollSeconds: number
  onClose: () => void
}) {
  // The open subtask's doc: undefined while it loads, null if dex has not mirrored it (yet).
  const [sub, setSub] = useState<Subtask | null | undefined>(undefined)
  const asked = useRef(subtaskId)
  asked.current = subtaskId
  useEffect(() => setSub(undefined), [subtaskId])
  usePoll(async () => {
    if (!subtaskId) return
    try {
      const got = await subtaskOf(task.project, task.id, subtaskId)
      if (asked.current === subtaskId) setSub(got)
    } catch {
      if (asked.current === subtaskId) setSub((s) => s ?? null)
    }
  }, pollSeconds, [task.id, subtaskId])

  const node = subtaskId ? latestByChain(task.graph?.nodes ?? []).get(subtaskId) : undefined
  const title = subtaskId ? sub?.title ?? node?.title ?? 'Subtask' : task.title
  const state = subtaskId ? sub?.state ?? node?.state ?? '' : task.state

  return (
    <section className="detail">
      <header className="detail-bar">
        {state && <span className={`chip ${state}`}>{STATE_LABEL[state] ?? state}</span>}
        {subtaskId ? (
          <nav className="detail-title crumbs" aria-label="Where you are">
            <button className="crumb" onClick={() => onSubtask(null)} title={`Back to ${task.title}`}>‹ {task.title}</button>
            <span className="crumb-sep" aria-hidden="true">/</span>
            <span className="crumb-here" title={title}>{title}</span>
          </nav>
        ) : (
          <span className="detail-title">{task.title}</span>
        )}
        <button className="ghost" onClick={onClose} aria-label="Close">✕</button>
      </header>
      <TaskBody key={subtaskId ?? ''} root={task} subtaskId={subtaskId} sub={sub} node={node}
        pollSeconds={pollSeconds} onSubtask={onSubtask} />
    </section>
  )
}

/** The tabs of the task open in TaskView (the root, or one subtask), and its follow-up line. */
function TaskBody({ root, subtaskId, sub, node, pollSeconds, onSubtask }: {
  root: Task
  subtaskId: string | null
  sub: Subtask | null | undefined
  node: GraphNode | undefined
  pollSeconds: number
  onSubtask: (chain: string | null) => void
}) {
  const [events, setEvents] = useState<TaskEvent[]>([])
  const [tab, setTab] = useState<Tab>('activity')
  // A tab is built the first time it is shown, then kept, with its place.
  const [shown, setShown] = useState<Set<Tab>>(() => new Set(['activity']))
  const open = (next: Tab) => { setTab(next); setShown((s) => new Set(s).add(next)) }
  const last = useRef(0)
  const activity = useStickToBottom(tab === 'activity')

  usePoll(async () => {
    const fresh = subtaskId
      ? await subtaskEventsOf(root.project, root.id, subtaskId, last.current)
      : await eventsOf(root.project, root.id, last.current)
    if (fresh.length) {
      last.current = Math.max(last.current, fresh[fresh.length - 1].seq)
      // Two reads can overlap (a slow one, then the tab shown again): keep each step once.
      setEvents((e) => {
        const after = e.length ? e[e.length - 1].seq : 0
        return [...e, ...fresh.filter((x) => x.seq > after)]
      })
    }
  }, pollSeconds, [root.id, subtaskId])

  // What is shown: the root's doc, or the subtask's (its graph node until the doc arrives).
  const it = subtaskId
    ? {
        state: sub?.state ?? node?.state ?? '', question: sub?.question ?? null, files: sub?.files ?? NO_FILES,
        summary: sub?.summary ?? null, error: sub?.error ?? null, attempts: sub?.attempts ?? node?.attempt,
      }
    : { state: root.state, question: root.question ?? null, files: root.files ?? NO_FILES, summary: root.summary ?? null,
        error: root.error ?? null, attempts: root.attempts }
  const target: Target = { project: root.project, taskId: root.id, subtaskId, state: it.state }
  const ready = usePackage(it.files)

  // Each attempt's summary is a step of its own, in order, so a follow-up and
  // what it did come after the summary before it. The task's `summary` field
  // only stands in when no summary step has arrived (an older task).
  const lateSummary = it.summary && !events.some((e) => e.kind === 'summary') ? it.summary : null
  const files = it.files
  const graphNodes = root.graph?.nodes ?? []
  const parentTitle = subtaskId && sub?.parent
    ? (sub.parent === root.id ? root.title : latestByChain(graphNodes).get(sub.parent)?.title ?? null)
    : null
  const withSubtasks = hasSubtasks(root)
  const asking = [...latestByChain(graphNodes).values()].filter((n) => n.chain !== root.id && waiting(n)).length

  return (
    <>
      <nav className="detail-tabs" role="tablist">
        {TABS.filter(([id]) => id !== 'subtasks' || withSubtasks).map(([id, label]) => (
          <button key={id} role="tab" aria-selected={tab === id} className={tab === id ? 'on' : ''} onClick={() => open(id)}>
            {label}{id === 'files' && files.length ? ` (${files.length})` : ''}
            {id === 'subtasks' && asking > 0 && (
              <span className="tab-alert" title={`${asking} waiting on an answer`}>{asking}</span>
            )}
          </button>
        ))}
      </nav>
      {/* Each stays mounted once shown, so it keeps its scroll position (and
          Files its open file) across a switch. */}
      <div className="detail-pane" ref={activity.box} onScroll={activity.onScroll} hidden={tab !== 'activity'}>
        <div className="detail-body" ref={activity.content}>
          {subtaskId ? (
            <p className="muted small">
              {parentTitle ? `Started by ${parentTitle}` : 'A task under this one'}
              {sub?.threadTitle ? ` · ${sub.threadTitle}` : ''}
              {sub?.createdAt ? ` · ${sub.createdAt.toDate().toLocaleString()}` : ''}
              {it.attempts && it.attempts > 1 ? ` · attempt ${it.attempts}` : ''}
            </p>
          ) : (
            <>
              <p className="muted small">
                {root.email} · {root.createdAt?.toDate().toLocaleString()}{root.machine ? ` · on ${root.machine}` : ''}
                {root.attempts && root.attempts > 1 ? ` · attempt ${root.attempts}` : ''}
              </p>
              {root.problem ? (
                <div className="problem card">
                  <div className="small muted label">Request</div>
                  <pre>{root.problem}</pre>
                  {root.attachments?.length ? (
                    <p className="small muted">Attached: {root.attachments.map((a) => a.name).join(', ')}</p>
                  ) : null}
                </div>
              ) : null}
            </>
          )}
          {subtaskId && sub === null && (
            <p className="muted small">dex has not mirrored this subtask yet; it appears here once it does.</p>
          )}
          <ol className="steps">
            {events.map((e) => e.kind === 'summary' ? (
              <li key={e.id} className="step summary-step"><Summary text={e.text} /></li>
            ) : e.kind === 'say' ? (
              <li key={e.id} className="step say"><Said text={e.text} when={e.ts?.toDate()} /></li>
            ) : (
              <li key={e.id} className={`step ${e.kind}`}>
                <span className="when">{e.ts?.toDate().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })}</span>
                <span className="what">{e.text}</span>
              </li>
            ))}
            {events.length === 0 && <li className="muted small">Nothing yet. This refreshes every {pollSeconds} s.</li>}
          </ol>
          {it.error && <p className="error">{it.error}</p>}
          {it.question && it.state === 'awaiting_input' && (
            <AnswerBox key={it.question.id} task={target} question={it.question} />
          )}
          {lateSummary && <Summary text={lateSummary} />}
        </div>
      </div>
      {shown.has('preview') && (
        <div className="detail-pane" hidden={tab !== 'preview'}>
          <div className="detail-body">{ready && <Preview files={files} />}</div>
        </div>
      )}
      {shown.has('files') && (
        <div className="detail-pane" hidden={tab !== 'files'}>
          <div className="detail-body">{ready && <FileBrowser files={files} />}</div>
        </div>
      )}
      {withSubtasks && shown.has('subtasks') && (
        <div className="detail-pane" data-graph-pane hidden={tab !== 'subtasks'}>
          <div className="detail-body">
            <Subtasks root={root} open={subtaskId} pollSeconds={pollSeconds} onSubtask={onSubtask} />
          </div>
        </div>
      )}
      <FollowUp task={target} />
    </>
  )
}

/** The Subtasks tab: the root and every task under it, drawn by dex's own
 *  FamilyGraph (each attempt a box, an arrow from what started it); a click
 *  opens that task here. A root mirrored without a graph lists its subtasks. */
function Subtasks({ root, open, pollSeconds, onSubtask }: {
  root: Task
  open: string | null
  pollSeconds: number
  onSubtask: (chain: string | null) => void
}) {
  const graph = useMemo<DexGraph | null>(() => root.graph ? {
    project: root.project,
    // FamilyGraph colours a box by its state: one waiting on a question shows
    // as waiting, whatever else its state says.
    nodes: root.graph.nodes.map((n) => ({
      kind: 'task', package: n.slug, threadId: null, costUsd: null, finishedAt: null,
      ...n, state: waiting(n) ? 'awaiting_input' : n.state,
    })) as DexGraph['nodes'],
    edges: root.graph.edges,
  } : null, [root.graph, root.project])
  const chainOf = useMemo(() => new Map(root.graph?.nodes.map((n) => [n.id, n.chain]) ?? []), [root.graph])
  const active = latestByChain(root.graph?.nodes ?? []).get(open ?? root.id)?.id ?? root.id
  const go = useCallback((id: string) => {
    const chain = chainOf.get(id) ?? id
    onSubtask(chain === root.id ? null : chain)
  }, [chainOf, onSubtask, root.id])

  const [list, setList] = useState<Subtask[] | null>(null)
  usePoll(async () => {
    if (graph) return
    try { setList(await subtasksOf(root.project, root.id)) } catch { /* shown as loading */ }
  }, pollSeconds, [root.id, !!graph])

  if (graph) {
    return (
      <div className="dex-viewer subtask-graph">
        <p className="muted small">
          Every task this one started, at any depth, and each attempt with an arrow from the one before.
          {open ? ' The open subtask is outlined.' : ''} Amber boxes are waiting on an answer; click a box to open it.
        </p>
        <FamilyGraph graph={graph} activeTaskId={active} onOpen={go} />
      </div>
    )
  }
  return (
    <ul className="tasks subtask-list">
      {list === null && <li className="muted small">Loading…</li>}
      {list?.map((t) => (
        <li key={t.id} className={`task ${t.id === open ? 'on' : ''}`}>
          <button className="task-btn" onClick={() => onSubtask(t.id === open ? null : t.id)}>
            <div className="task-title">{t.title}</div>
            <div className="task-meta small muted">
              <span className={`chip ${t.state}`}>{STATE_LABEL[t.state] ?? t.state}</span>
              {ACTIVE.has(t.state) && t.activity ? <span className="activity">{t.activity}</span> : null}
            </div>
          </button>
        </li>
      ))}
    </ul>
  )
}

/** What the agent said to the person (a `say` event, mirrored for game
 *  chats): its message, as a chat bubble rather than a step line. */
function Said({ text, when }: { text: string; when?: Date }) {
  const html = useMemo(() => DOMPurify.sanitize(marked.parse(text, { async: false }) as string), [text])
  return (
    <div className="said">
      <div className="said-who small muted">
        dex{when ? ` · ${when.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}` : ''}
      </div>
      <div className="said-text prose" dangerouslySetInnerHTML={{ __html: html }} />
    </div>
  )
}

const SUMMARY_WORDS = 500

/** The source up to its `limit`th word, or null when it is no longer than that. */
function firstWords(text: string, limit: number): string | null {
  const words = /\S+/g
  let count = 0
  let match: RegExpExecArray | null
  while ((match = words.exec(text))) {
    count += 1
    if (count === limit) {
      const end = match.index + match[0].length
      return text.slice(end).trim() ? text.slice(0, end) : null
    }
  }
  return null
}

/** An attempt's closing summary: its first 500 words, and a button to show
 *  the rest and fold it again. */
function Summary({ text }: { text: string }) {
  const [open, setOpen] = useState(false)
  const short = useMemo(() => firstWords(text, SUMMARY_WORDS), [text])
  const shown = open || short === null ? text : `${short} …`
  const html = useMemo(() => DOMPurify.sanitize(marked.parse(shown, { async: false }) as string), [shown])
  return (
    <div className="summary card">
      <div className="small muted label">Summary</div>
      <div className="prose" dangerouslySetInnerHTML={{ __html: html }} />
      {short !== null && (
        <button className="ghost small summary-toggle" onClick={() => setOpen((o) => !o)} aria-expanded={open}>
          {open ? 'Show less' : '… Show more'}
        </button>
      )}
    </div>
  )
}

type Tab = 'activity' | 'preview' | 'files' | 'subtasks'
const TABS: [Tab, string][] = [['activity', 'Activity'], ['preview', 'Preview'], ['files', 'Files'], ['subtasks', 'Subtasks']]

/** Hands the task's uploaded files to dex's viewers (viewers/api.ts), under
 *  the made-up root `pkg/`; true once they have them. */
function usePackage(files: TaskFile[] | undefined): boolean {
  const [ready, setReady] = useState(false)
  useLayoutEffect(() => {
    setFiles(files ?? [])
    setReady(true)
  }, [files])
  return ready
}

const inPackage = (files: TaskFile[], root = ROOT) => files.filter((f) => f.available).map((f) => `${root}/${f.path}`)
const shortName = (path: string, root = ROOT) => path.slice(root.length + 1)
const EXPLANATION = /(^|\/)(explanation|SPEC|IDEAS)\.md$/

/** What the package is for, at a glance: every file a project widget opens,
 *  one at a time (dex's own slideshow), then its explanation. */
function Preview({ files, root = ROOT }: { files: TaskFile[]; root?: string }) {
  const paths = inPackage(files, root)
  const [slides, setSlides] = useState(0)
  const explanation = paths.find((p) => EXPLANATION.test(shortName(p, root)))
  return (
    <div className="dex-viewer remote-viewer preview">
      <div className="viewer-body">
        <WidgetSlideshow paths={paths} label={(p) => shortName(p, root)} onCount={setSlides} />
        {explanation && <AssetView key={explanation} path={explanation} />}
        {!slides && !explanation && (
          <p className="muted small">
            {paths.length ? 'Nothing to preview: no file here has a widget, and there is no explanation. See Files.' : 'No files yet.'}
          </p>
        )}
      </div>
    </div>
  )
}

/** The package's files by kind (dex's own list), and the one opened, in dex's
 *  own viewer, with a button to download it. */
function FileBrowser({ files, root = ROOT }: { files: TaskFile[]; root?: string }) {
  const [opened, setOpened] = useState<string | null>(null)
  const paths = inPackage(files, root)
  const waiting = files.length - paths.length
  const file = opened ? files.find((f) => `${root}/${f.path}` === opened) : undefined
  if (opened && file) {
    return (
      <div className="dex-viewer remote-viewer opened">
        <header className="file-bar">
          <button className="back-btn" onClick={() => setOpened(null)} aria-label="Back to the files">‹</button>
          <span className="viewer-path" title={file.path}>{file.path}</span>
          <DownloadButton file={file} />
        </header>
        <div className="viewer-body">
          <AssetView key={opened} path={opened} />
        </div>
      </div>
    )
  }
  return (
    <div className="dex-viewer remote-viewer files-list">
      <div className="viewer-body">
        {paths.length > 0 && <FileGroups files={paths} label={(p) => shortName(p, root)} onOpen={setOpened} />}
        {waiting > 0 && <p className="muted small">{waiting} more file{waiting === 1 ? '' : 's'} still uploading.</p>}
        {files.length === 0 && <p className="muted small">No files yet.</p>}
      </div>
    </div>
  )
}

/** Saves the file to this computer: fetched through Firebase (checked by the
 *  storage rules), then handed to the browser as a download. */
function DownloadButton({ file }: { file: TaskFile }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const name = file.path.split('/').pop() ?? 'file'
  const download = async () => {
    setBusy(true)
    setError('')
    try {
      const url = URL.createObjectURL(await fetchFile(file.object))
      const a = document.createElement('a')
      a.href = url
      a.download = name
      a.click()
      setTimeout(() => URL.revokeObjectURL(url), 60_000)
    } catch (e) {
      setError(String((e as Error).message ?? e))
    } finally {
      setBusy(false)
    }
  }
  return (
    <span className="download">
      {error && <span className="error small" title={error}>Download failed</span>}
      <button className="ghost icon" onClick={() => void download()} disabled={busy}
        aria-label={`Download ${name}`} title={`Download ${name}`}>
        <svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true" fill="none" stroke="currentColor"
          strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
          <path d="M12 4v11" /><path d="m7 10 5 5 5-5" /><path d="M5 20h14" />
        </svg>
      </button>
    </span>
  )
}

function AnswerBox({ task, question }: { task: Target; question: Question }) {
  // The answer is kept in this browser like any other chat text, until it is
  // sent: keyed by the task (and the subtask's line it answers on) and the
  // question, so a refresh mid-answer does not take it with it.
  const draftKey = `answer:${task.project}:${task.taskId}${task.subtaskId ? `:${task.subtaskId}` : ''}:${question.id}`
  const [text, setText] = useState(() => readDraft(draftKey))
  const type = (value: string) => { setText(value); writeDraft(draftKey, value) }
  const [state, setState] = useState<'idle' | 'sending' | 'sent'>('idle')
  const [error, setError] = useState('')
  const send = async (value: string) => {
    if (!value.trim() || state === 'sending') return
    setState('sending')
    setError('')
    try {
      await answer(task.project, task.taskId, question.id, value.trim(), task.subtaskId)
      writeDraft(draftKey, '')
      setState('sent')
    } catch (e) {
      setError(String((e as Error).message ?? e))
      setState('idle')
    }
  }
  return (
    <div className="question card">
      <div className="small muted label">dex is asking</div>
      <p className="question-text">{question.text}</p>
      {state === 'sent' ? (
        <p className="muted small">Answer sent. The task goes on once its dex picks it up (within about 15 s).</p>
      ) : (
        <>
          {question.options.length > 0 && (
            <div className="options">
              {question.options.map((o) => (
                <button key={o} className="ghost" disabled={state === 'sending'} onClick={() => void send(o)}>{o}</button>
              ))}
            </div>
          )}
          <div className="composer-row">
            <input className="answer-input" placeholder="Or write an answer" value={text}
              onChange={(e) => type(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter') void send(text) }} />
            <button className="primary" disabled={!text.trim() || state === 'sending'} onClick={() => void send(text)}>Answer</button>
          </div>
        </>
      )}
      {error && <p className="error small">{error}</p>}
    </div>
  )
}
