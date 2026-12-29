import { Suspense, lazy, useCallback, useEffect, useMemo, useReducer, useRef, useState } from 'react'
import type { CSSProperties, ReactNode } from 'react'
import {
  can, confirmPlan, logout, projectSkills, tieThread, createProject, createThread, deleteThread, getHealth, getMe, getSettings,
  getTask, getTaskEvents, getThread, listPackages, listProjects, listTasks, listThreads,
  markProjectViewed, markThreadViewed,
  openStream,
  sendMessage,
  setAutoApprove,
  getKnowledgeGraph,
  type Me,
} from './api'
import { initialState, reduce, type TaskView } from './store'
import { notifyAssetChanged } from './assetChanges'
import type { Health, PlannedTask, Project, Routed, ThreadSummary } from './types'
import { Chat } from './components/Chat'
import { Composer } from './components/Composer'
import { ProjectPicker } from './components/ProjectPicker'
import { SettingsMenu } from './components/SettingsMenu'
import { IconTips } from './components/IconTips'
import { ChangePassword, SignIn, Unauthorized } from './components/SignIn'
import { UserAdmin } from './components/UserAdmin'
// Three.js is nowhere near this, but the table is admin-only and rarely
// opened; no reason for it to sit in the first load.
const SkillAdmin = lazy(() =>
  import('./components/SkillAdmin').then((m) => ({ default: m.SkillAdmin })),
)
import { TaskPanel } from './components/TaskPanel'
import { TaskGraph } from './components/TaskGraph'
import { NotificationsButton, useNotifications, type Notice } from './notifications'
import type { ViewerTarget } from './components/Viewer'
import { canGoBack, navState, placeFromUrl, record, type Overlay, type Place, type TaskTab, type View } from './navigation'
import { useSplit, useViewport } from './split'

// highlight.js (and, for markdown, mermaid) only load when something is opened.
const Viewer = lazy(() => import('./components/Viewer').then((m) => ({ default: m.Viewer })))
const LineageView = lazy(() => import('./components/LineageView').then((m) => ({ default: m.LineageView })))
const KnowledgeGraph = lazy(() => import('./components/KnowledgeGraph').then((m) => ({ default: m.KnowledgeGraph })))
const CostDashboard = lazy(() =>
  import('./components/CostDashboard').then((m) => ({ default: m.CostDashboard })),
)
const Feed = lazy(() => import('./components/Feed').then((m) => ({ default: m.Feed })))
const GuideEditor = lazy(() =>
  import('./components/GuideEditor').then((m) => ({ default: m.GuideEditor })),
)
const PackageLibrary = lazy(() =>
  import('./components/PackageLibrary').then((m) => ({ default: m.PackageLibrary })),
)


/** The canvas views, in the order they appear in the header. */
const VIEWS = [
  { key: 'home' as const, icon: '🏠', label: 'Home' },
  { key: 'chat' as const, icon: '💬', label: 'Chat' },
  { key: 'feed' as const, icon: '📺', label: 'Review feed' },
  { key: 'library' as const, icon: '📚', label: 'Library' },
  // Ideation's log and proposals, for a project with the Power skill (design/24).
  { key: 'ideas' as const, icon: '💡', label: 'Ideas' },
  // The live task graph: what runs, what waits, and on what (design/18).
  { key: 'graph' as const, icon: '🕸', label: 'Task graph' },
  // The lineage graph: the same idea explored by different tasks, dotted.
  { key: 'lineage' as const, icon: '🧬', label: 'Lineage' },
  // The project's knowledge graph: the ontology skill's entities and relations.
  { key: 'kg' as const, icon: '🧠', label: 'Knowledge graph' },
]

const CHAT_OPEN_KEY = 'dex.menu.chat'

function rememberedChatOpen(): boolean {
  try {
    return localStorage.getItem(CHAT_OPEN_KEY) !== 'false'
  } catch {
    return true
  }
}

/** The place the URL is pointing at: project, thread, and which tab. */
function urlState(): {
  project: string | null
  thread: string | null
  view: View
} {
  const params = new URLSearchParams(window.location.search)
  const view = params.get('view')
  return {
    project: params.get('project'),
    thread: params.get('thread'),
    // The bare address is the prompt screen; a thread in it is that thread.
    view:
      view === 'feed' || view === 'library' || view === 'ideas' || view === 'graph' || view === 'lineage' || view === 'kg' ? view : params.get('thread') ? 'chat' : 'home',
  }
}

// Stream events that change the task graph (design/18).
const GRAPH_EVENTS = new Set<string>(['task_created', 'task_state', 'task_dependency', 'task_message_delivered'])

/** `items` with the first one matching moved to the front (the same array when it already is). */
function toFront<T>(items: T[], match: (item: T) => boolean): T[] {
  const at = items.findIndex(match)
  if (at <= 0) return items
  return [items[at], ...items.slice(0, at), ...items.slice(at + 1)]
}

/** Panes sit side by side from this width (styles.css, desktop). */
const WIDE_FROM = 1000
/** The narrowest the chat column may be squeezed to by either divider. */
const MAIN_MIN = 360
const SIDE_MIN = 320

export default function App() {
  // A reload keeps the history entry: its panes come back too (navigation.ts).
  const restored = useRef<Place | null>(navState()?.place ?? null).current
  const [state, dispatch] = useReducer(reduce, initialState)
  const [threads, setThreads] = useState<ThreadSummary[]>([])
  const mainThread = threads.find((t) => t.kind === 'main')
  const [chatOpen, setChatOpen] = useState(rememberedChatOpen)
  const pickChatOpen = (open: boolean) => {
    setChatOpen(open)
    try {
      localStorage.setItem(CHAT_OPEN_KEY, String(open))
    } catch {
      // Not kept, then: it still works until the page closes.
    }
  }
  const [threadId, setThreadId] = useState<string | null>(urlState().thread)
  const openThread = threads.find((t) => t.id === threadId)
  const [health, setHealth] = useState<Health | null>(null)
  const [fatal, setFatal] = useState<string | null>(null)
  /** Who the caller is. null while the first /api/auth/me is in flight. */
  const [me, setMe] = useState<Me | null>(null)
  const [showUsers, setShowUsers] = useState(restored?.overlay === 'users')
  const [showSkills, setShowSkills] = useState(restored?.overlay === 'skills')
  /** The change-my-password form, opened from the settings menu. */
  const [showPassword, setShowPassword] = useState(false)
  const [planning, setPlanning] = useState(false)
  // The history entry's place on a reload; else what the URL says (a pasted link).
  const fromUrl = useRef(placeFromUrl()).current
  const [activeTaskId, setActiveTaskId] = useState<string | null>(restored ? restored.task : fromUrl.task)
  // The task panel's tab, for the task it was chosen on: any other task opens on
  // Activity, and a subtask opened from a Subtasks tab opens on its own. Part of
  // the place, so back to a parent lands on the tab it was left on.
  const [chosenTab, setChosenTab] = useState<{ task: string | null; tab: TaskTab }>(
    restored ? { task: restored.task, tab: restored.taskTab ?? 'activity' } : { task: fromUrl.task, tab: fromUrl.taskTab })
  const taskTab: TaskTab = chosenTab.task === activeTaskId ? chosenTab.tab : 'activity'
  const [viewing, setViewing] = useState<ViewerTarget | null>(restored ? restored.viewing : fromUrl.viewing)
  const [drawerOpen, setDrawerOpen] = useState(false)
  const [threadError, setThreadError] = useState<string | null>(null)
  const [showCosts, setShowCosts] = useState(restored?.overlay === 'costs')
  const [showGuide, setShowGuide] = useState(restored?.overlay === 'guide')
  /** The thread a hide has been asked for but not yet confirmed. */
  const [confirmHide, setConfirmHide] = useState<ThreadSummary | null>(null)
  const [projects, setProjects] = useState<Project[]>([])
  // Seeded from the URL so a reload stays where you were rather than falling
  // back to the default project. The URL is the single source of truth for
  // these three, which also makes a view shareable.
  const [project, setProject] = useState<string | null>(urlState().project)
  /** The main column shows either the conversation or the review feed. */
  const [view, setView] = useState<View>(urlState().view)
  /** Whether this project has a pose library worth offering a tab for. */
  const [hasPackages, setHasPackages] = useState(false)
  const loaded = useRef<Set<string>>(new Set())
  const [graphChanges, setGraphChanges] = useState(0)
  // What needs the operator, from the same stream (notifications/).
  const notices = useNotifications()
  const observeNotice = notices.observe

  // One stream for the whole app; tasks and threads are demultiplexed by the store.
  useEffect(() => {
    const close = openStream(
      (event) => {
        dispatch({ type: 'event', event })
        observeNotice(event)
        // The task graph refetches on what changes it (a task made, moved on,
        // or made to wait on another), not on every streamed token.
        if (GRAPH_EVENTS.has(event.type)) setGraphChanges((n) => n + 1)
        // Open viewers refresh from this, throttled per file (assetChanges.ts).
        if (event.type === 'asset' && event.change !== 'deleted') notifyAssetChanged(event.path)
        // A note typed into a finished task starts a follow-up; follow it, or
        // the reply would appear on a task the reader is not looking at.
        if (event.type === 'task_message_delivered') {
          setActiveTaskId((current) => (current === event.taskId ? event.startedTaskId : current))
          // The same in a Library package's Activity tab: the note started the
          // package's next run, which is now the one that last wrote it.
          setViewing((current) =>
            current?.kind === 'package' && current.taskId === event.taskId
              ? { ...current, taskId: event.startedTaskId }
              : current,
          )
        }
        // Planning is server-side state: another tab, or this one before a
        // reload, may have started it. Follow it rather than only tracking the
        // call this tab made.
        if (event.type === 'thread_busy') {
          setThreadId((current) => {
            if (event.threadId === current) setPlanning(event.busy)
            return current
          })
        }
      },
      (up) => dispatch({ type: 'connection', up }),
    )
    return close
  }, [observeNotice])

  // Notices name their task and tell a root task from a child step by these.
  const { seedTasks, nameThreads } = notices
  useEffect(() => seedTasks(Object.values(state.tasks).map((v) => v.task)), [state.tasks, seedTasks])

  // The project picker's dots: green for a project with a task running now.
  // The tasks this page holds are live (the stream); the server's count covers
  // the rest, and is fetched again whenever a task here starts or stops, when
  // the picker opens, and every 30 s.
  const runningIds = Object.values(state.tasks)
    .filter((v) => v.task.state === 'running')
    .map((v) => v.task.id)
    .sort()
    .join(' ')
  const refreshProjects = useCallback(() => {
    listProjects().then((r) => setProjects(r.projects)).catch(() => {})
  }, [])
  useEffect(() => {
    refreshProjects()
    const every = window.setInterval(() => !document.hidden && refreshProjects(), 30_000)
    return () => window.clearInterval(every)
  }, [runningIds, refreshProjects])
  const runningProjects = useMemo(() => {
    const on = new Set(projects.filter((p) => p.running > 0).map((p) => p.slug))
    for (const v of Object.values(state.tasks)) {
      if (v.task.state === 'running' && v.task.project) on.add(v.task.project)
    }
    return on
  }, [projects, state.tasks])
  useEffect(() => nameThreads(threads), [threads, nameThreads])

  useEffect(() => {
    // Identity first: an unauthenticated visitor must not trigger a wall of
    // failing requests, and /api/auth/me answers for everyone including nobody.
    getMe()
      .then(setMe)
      .catch(() =>
        // Cannot reach the server at all: fall back to treating the install as
        // open so the existing "can't reach the server" screen is what shows,
        // rather than a sign-in page that would also fail.
        setMe({ state: 'open', user: null, googleEnabled: false, passwordEnabled: false }),
      )
    getHealth().then(setHealth).catch((err: Error) => setFatal(err.message))
    getSettings()
      .then((s) => dispatch({ type: 'autoApprove', enabled: s.settings.auto_approve }))
      .catch(() => {})
    listTasks().then((tasks) => dispatch({ type: 'tasks', tasks })).catch(() => {})
    listProjects()
      .then((r) => {
        setProjects(r.projects)
        setProject((current) => {
          // A project named in the URL wins, but only if it still exists.
          if (current && r.projects.some((p) => p.slug === current)) return current
          // Otherwise the one opened last: the list comes last-viewed first.
          // Falling back to the server's default instead would open it and so
          // put it at the top, losing the order on every fresh visit.
          return r.projects[0]?.slug ?? r.default
        })
      })
      .catch((err: Error) => setFatal(err.message))
  }, [])

  // Every pane the reader opens is a step back walks through (navigation.ts).
  // A handler the reader triggers calls `go()` before changing what is shown,
  // and the change is pushed as a new history entry; anything the app changes
  // by itself (a default project or thread, a follow-up task) replaces the
  // entry instead. Back, the browser's or a pane's ‹, restores the place before.
  // Until when the next change counts as the reader's: a `go()` that changed
  // nothing (the thread already open) must not make a later automatic change a step.
  const pushUntil = useRef(0)
  const go = useCallback(() => {
    pushUntil.current = Date.now() + 1000
  }, [])
  const overlay: Overlay = showCosts ? 'costs' : showGuide ? 'guide' : showUsers ? 'users' : showSkills ? 'skills' : null
  useEffect(() => {
    if (!project) return
    record({ project, thread: threadId, view, task: activeTaskId, taskTab: activeTaskId ? taskTab : undefined, viewing, overlay },
      Date.now() < pushUntil.current)
    pushUntil.current = 0
  }, [project, threadId, view, activeTaskId, taskTab, viewing, overlay])

  // Back and forward: the entry's place, restored as it was.
  useEffect(() => {
    const onPop = () => {
      const place = navState()?.place
      if (!place) return
      pushUntil.current = 0
      setProject((current) => {
        if (current !== place.project) loaded.current.clear()
        return place.project
      })
      setThreadId(place.thread)
      setView(place.view)
      setActiveTaskId(place.task)
      setChosenTab({ task: place.task, tab: place.taskTab ?? 'activity' })
      setViewing(place.viewing)
      setShowCosts(place.overlay === 'costs')
      setShowGuide(place.overlay === 'guide')
      setShowUsers(place.overlay === 'users')
      setShowSkills(place.overlay === 'skills')
    }
    window.addEventListener('popstate', onPop)
    return () => window.removeEventListener('popstate', onPop)
  }, [])

  /** A pane's ‹: one step back in dex, or `otherwise` (close it) when it is the first. */
  const back = useCallback((otherwise: () => void) => {
    if (canGoBack()) window.history.back()
    else {
      go()
      otherwise()
    }
  }, [go])

  /** Opens one full pane (they share a column, so the others close), as a step. */
  const openPane = useCallback((pane: Overlay) => {
    go()
    setShowCosts(pane === 'costs')
    setShowGuide(pane === 'guide')
    setShowUsers(pane === 'users')
    setShowSkills(pane === 'skills')
  }, [go])

  /** Opens something in the viewer, as a step back can return from. */
  const openViewer = useCallback((target: ViewerTarget) => {
    go()
    setViewing(target)
  }, [go])

  // What the reader opens orders the lists, last opened first: the server
  // records it and sorts by it, and the lists on screen move it to the top
  // straight away rather than at the next fetch.
  useEffect(() => {
    if (!project) return
    markProjectViewed(project).catch(() => {})
    setProjects((all) => toFront(all, (p) => p.slug === project))
  }, [project])
  useEffect(() => {
    if (!threadId) return
    markThreadViewed(threadId).catch(() => {})
    setThreads((all) => toFront(all, (t) => t.id === threadId))
  }, [threadId])

  // The Poses tab appears only for a project that has any.
  useEffect(() => {
    if (!project) return
    setHasPackages(false)
    listPackages(project)
      .then(({ packages }) => setHasPackages(packages.length > 0))
      .catch(() => {})
  }, [project])

  const [enabledSkills, setEnabledSkills] = useState<string[]>([])
  useEffect(() => {
    if (!project) return
    let live = true
    projectSkills(project)
      .then((r) => {
        if (!live) return
        const names = r.skills.map((s) => s.name)
        setEnabledSkills(names)
        // A link or a project switch can land on Ideas where there are none.
        if (!names.includes('power')) setView((current) => (current === 'ideas' ? 'home' : current))
      })
      .catch(() => live && setEnabledSkills([]))
    return () => { live = false }
  }, [project])

  // Threads belong to a project, so switching project reloads the list.
  useEffect(() => {
    if (!project) return
    listThreads(project)
      .then(async (existing) => {
        setThreads(existing)
        setThreadId((current) => {
          // Keep the thread the URL asked for, when this project has it.
          if (current && existing.some((t) => t.id === current)) return current
          return (existing.find((t) => t.kind === 'main') ?? existing[0])?.id ?? null
        })
        if (existing.length === 0) setThreadId((await createThread(project)).id)
      })
      .catch((err: Error) => setFatal(err.message))
  }, [project])

  // Read a thread's stored history. Called on open, and again after anything
  // the event stream cannot express as a patch — an archived task leaves the
  // thread altogether, and a restart resets a row rather than changing it.
  const loadThread = useCallback(async (id: string) => {
    setThreadError(null)
    try {
      const { thread, tasks } = await getThread(id)
      dispatch({ type: 'messages', threadId: thread.id, messages: thread.messages })
      // Postgres returns every task of the thread, whichever process ran it,
      // so there is nothing to reconstruct from message snapshots.
      dispatch({ type: 'tasks', tasks })
      // A call may already be in flight, started before this page loaded.
      setPlanning(thread.planning === true)
    } catch (err) {
      // Never fail silently: an empty thread and a thread that failed to load
      // look identical otherwise.
      loaded.current.delete(id)
      setThreadError((err as Error).message)
    }
  }, [])

  // Read a task's own history the first time it is opened. The live stream
  // replays only the most recent events across every task, so a task from an
  // earlier session — or one restarted from one — arrives with nothing to
  // show until this asks for it.
  //
  // The same for the task a Library package's Activity tab shows, once that
  // tab is opened: a package viewed for its files costs no event history.
  const historyLoaded = useRef<Set<string>>(new Set())
  const [packageTaskId, setPackageTaskId] = useState<string | null>(null)
  useEffect(() => {
    for (const id of [activeTaskId, packageTaskId]) {
      if (!id || historyLoaded.current.has(id)) continue
      historyLoaded.current.add(id)
      getTaskEvents(id)
        .then((events) => dispatch({ type: 'taskEvents', events }))
        .catch(() => {
          // Nothing to show is the state it was already in; let it be retried.
          historyLoaded.current.delete(id)
        })
    }
  }, [activeTaskId, packageTaskId])

  // The task itself, when the listing did not carry it.
  //
  // The panel renders only what is in the task map, and the map is filled from
  // `/api/tasks`, which returns the newest 200 non-archived rows. A thread
  // message links back to a run by id and lives forever; the window is 200
  // rows wide and there are already 711. When the id falls outside it, opening
  // the run did nothing at all — no panel, no error, a button that swallowed
  // the click.
  const taskLoaded = useRef<Set<string>>(new Set())
  useEffect(() => {
    if (!activeTaskId || state.tasks[activeTaskId]) return
    if (taskLoaded.current.has(activeTaskId)) return
    taskLoaded.current.add(activeTaskId)
    const wanted = activeTaskId
    getTask(wanted)
      .then((task) => dispatch({ type: 'tasks', tasks: [task] }))
      .catch(() => {
        // Deleted, or not this operator's to see. Close rather than leave a
        // button that swallows the click.
        taskLoaded.current.delete(wanted)
        setActiveTaskId((current) => (current === wanted ? null : current))
      })
  }, [activeTaskId, state.tasks])
  useEffect(() => {
    if (!packageTaskId || state.tasks[packageTaskId] || taskLoaded.current.has(packageTaskId)) return
    taskLoaded.current.add(packageTaskId)
    const wanted = packageTaskId
    getTask(wanted)
      .then((task) => dispatch({ type: 'tasks', tasks: [task] }))
      .catch(() => taskLoaded.current.delete(wanted))
  }, [packageTaskId, state.tasks])

  // Load a thread's stored history the first time it is opened.
  useEffect(() => {
    if (!threadId || loaded.current.has(threadId)) return
    loaded.current.add(threadId)
    void loadThread(threadId)
  }, [threadId, loadThread])

  // Scoped to the current project: an unscoped refetch repopulates the sidebar
  // with every project's threads, which is how threads looked unscoped even
  // though the store filters correctly.
  const refreshThreads = useCallback(() => {
    if (!project) return
    listThreads(project).then(setThreads).catch(() => {})
  }, [project])

  // What the last message attached, so the plan it produces can hand the same
  // files to every task it creates. A plan is confirmed in a separate request,
  // which does not otherwise know the message existed.
  const pendingUploads = useRef<string[]>([])

  const send = useCallback(
    async (text: string, uploads: string[] = [], to = threadId) => {
      if (!to) return
      setPlanning(true)
      pendingUploads.current = uploads
      try {
        const { routed } = await sendMessage(to, text, uploads)
        refreshThreads()
        // Main is for delegating from, so it stays open. Anywhere else it was the wrong thread.
        if (routed && threads.find((t) => t.id === to)?.kind !== 'main') setThreadId(routed.threadId)
      } catch (err) {
        // The server already recorded the failure as a thread message; this
        // only covers the case where the request never landed.
        if (!(err instanceof Error && err.message.startsWith('50'))) setFatal(String(err))
      } finally {
        setPlanning(false)
      }
    },
    [threadId, threads, refreshThreads],
  )

  /** Other work posted in a task's activity: follow it to where it went. */
  const followRouted = (routed: Routed) => {
    refreshThreads()
    go()
    setThreadId(routed.threadId)
    setActiveTaskId(routed.taskId ?? null)
    setViewing(null)
    setView('chat')
  }

  const confirm = useCallback(
    async (tasks: PlannedTask[]) => {
      if (!threadId) return
      const created = await confirmPlan(threadId, tasks, pendingUploads.current)
      dispatch({ type: 'tasks', tasks: created })
      // One task is unambiguous: opening it is what you wanted to look at.
      // Several are not — picking the first would hide the other twenty-nine
      // behind a pane nobody asked for, and the thread is where they all are.
      if (created.length === 1) {
      go()
      setActiveTaskId(created[0].id)
    }
      refreshThreads()
    },
    [threadId, refreshThreads, go],
  )

  /** A notice clicked in the panel: its task, or its thread, as a step. */
  const openNotice = useCallback(
    (notice: Notice) => {
      go()
      setShowCosts(false)
      setShowGuide(false)
      setShowUsers(false)
      setShowSkills(false)
      setViewing(null)
      setDrawerOpen(false)
      setView('chat')
      if (notice.threadId) setThreadId(notice.threadId)
      setActiveTaskId(notice.taskId)
      const switchTo = (slug: string | null | undefined) => {
        if (!slug) return
        setProject((current) => {
          if (current !== slug) loaded.current.clear()
          return slug
        })
      }
      if (notice.project) switchTo(notice.project)
      // A thread notice may not know its project; the thread does.
      else if (notice.threadId)
        getThread(notice.threadId)
          .then(({ thread }) => switchTo(thread.project))
          .catch(() => {})
    },
    [go],
  )

  /** The ✕ beside the bell: every side pane closed, back to the main view, as one step. */
  const closeSides = () => {
    go()
    setActiveTaskId(null)
    setViewing(null)
    setShowCosts(false)
    setShowGuide(false)
    setShowUsers(false)
    setShowSkills(false)
  }

  /** On a phone a pane covers the page, so going anywhere else has to close it.
      Beside the page, on a wide screen, it can stay. */
  const leavePanes = () => {
    if (viewport.wide) return
    setActiveTaskId(null)
    setViewing(null)
    setShowCosts(false)
    setShowGuide(false)
    setShowUsers(false)
    setShowSkills(false)
  }

  const showView = (next: View) => {
    go()
    leavePanes()
    setView(next)
    setDrawerOpen(false)
  }

  const showPane = (pane: Overlay) => {
    leavePanes()
    openPane(pane)
  }

  const menuItem = (icon: string, label: ReactNode, on: boolean, act: () => void) => (
    <button
      className={`menu-item ${on ? 'on' : ''}`}
      aria-current={on ? 'page' : undefined}
      onClick={() => {
        act()
        setDrawerOpen(false)
      }}
    >
      <span className="menu-icon" aria-hidden="true">{icon}</span>
      <span className="menu-label">{label}</span>
    </button>
  )

  const newThread = async () => {
    const thread = await createThread(project ?? undefined)
    setThreads((current) => [thread, ...current])
    go()
    leavePanes()
    setThreadId(thread.id)
    setView('chat')
    setActiveTaskId(null)
    setViewing(null)
    setDrawerOpen(false)
  }

  // Hides rather than deletes: the row, its messages and its tasks all stay.
  const hideThread = async (id: string) => {
    setConfirmHide(null)
    await deleteThread(id)
    loaded.current.delete(id)
    const remaining = threads.filter((t) => t.id !== id)
    setThreads(remaining)
    if (threadId === id) setThreadId(remaining[0]?.id ?? (await createThread(project ?? undefined)).id)
  }

  // Pane widths on a wide screen (styles.css, desktop): threads | main |
  // side column, both dividers draggable. The chat keeps at least MAIN_MIN,
  // so neither column can push it off the screen.
  const viewport = useViewport(WIDE_FROM)
  const sideOpen = Boolean((activeTaskId && state.tasks[activeTaskId]) || viewing || showCosts || showGuide || showUsers || showSkills)
  const threadsSplit = useSplit({
    key: 'threads', label: 'Threads width', defaultSize: 280, min: 200,
    max: Math.min(480, viewport.width - MAIN_MIN - (sideOpen ? SIDE_MIN : 0)),
  })
  const sideSplit = useSplit({
    key: 'side', label: 'Side pane width', after: true, min: SIDE_MIN,
    defaultSize: Math.max(360, Math.round(viewport.width * 0.34)),
    max: viewport.width - threadsSplit.size - MAIN_MIN,
  })

  // Resolved before anything else renders. `state` distinguishes the three
  // cases a 401 alone could not: nobody signed in, signed in without a role,
  // and an install with no sign-in configured at all.
  if (me === null) {
    return <div className="gate" aria-busy="true" />
  }
  if (me.state === 'anonymous') {
    return <SignIn onSignedIn={() => location.reload()} />
  }
  if (me.state === 'unauthorised') {
    return <Unauthorized user={me.user} onSignedOut={() => location.reload()} />
  }
  if (me.state === 'password_change') {
    // A role they cannot use yet. Every other request answers 428, so this is
    // a gate rather than a banner over an app that would be a wall of errors.
    return (
      <ChangePassword
        user={me.user}
        onChanged={() => location.reload()}
        onSignedOut={() => location.reload()}
      />
    )
  }

  // What this person may do, decided once from what the server sent. An
  // `open` install or a service token has no user and may do everything, which
  // is the pre-auth behaviour these flags must not change.
  const unrestricted = me.state === 'open' || me.state === 'service'
  const mayRun = unrestricted || can(me.user, 'run_tasks')
  const mayDesign = unrestricted || can(me.user, 'design')
  const mayManageProjects = unrestricted || can(me.user, 'manage_projects')
  // Skills are admin-only, but an open install has no admin to sign in as:
  // the server lets it manage them, so the menu must too.
  const mayManageSkills = unrestricted || can(me.user, 'manage_users')

  if (fatal) {
    return (
      <div className="fatal">
        <h1>dex can't reach the server</h1>
        <p className="error">{fatal}</p>
        <p className="muted">
          Start it with <code>.venv/bin/dex</code> and open the URL it prints.
        </p>
      </div>
    )
  }

  const messages = threadId ? state.threadMessages[threadId] ?? [] : []
  const activeTask = activeTaskId ? state.tasks[activeTaskId] : undefined

  return (
    <div
      className={`app ${activeTask ? 'with-panel' : ''} ${sideOpen ? 'sides-open' : ''} ${
        viewing || showCosts || showGuide || showUsers || showSkills ? 'with-viewer' : ''
      }`}
      style={
        viewport.wide
          ? ({ '--threads-w': `${threadsSplit.size}px`, '--side-w': `${sideSplit.size}px` } as CSSProperties)
          : undefined
      }
    >
      <IconTips />
      {/* Phones stack the panes, so there is nothing to divide there. */}
      {viewport.wide && (
        <div className="split-handle" style={{ left: threadsSplit.size }} {...threadsSplit.handle} />
      )}
      {viewport.wide && sideOpen && (
        <div className="split-handle end" style={{ right: sideSplit.size }} {...sideSplit.handle} />
      )}
      {/* Outside the header, whose blur would pin it there instead of to the screen. */}
      <button className="icon-btn menu" onClick={() => setDrawerOpen((open) => !open)} aria-expanded={drawerOpen} aria-label={notices.unread ? `Menu — ${notices.unread} unread` : 'Menu'}>
        ☰
        {/* The bell is in there, out of sight on a phone. */}
        {notices.unread > 0 && <span className="menu-unread" aria-hidden="true" />}
      </button>
      <aside className={`threads ${drawerOpen ? 'open' : ''}`}>
        <div className="threads-head">
        <ProjectPicker
          projects={projects}
          current={project}
          onSelect={(slug) => {
            go()
            leavePanes()
            setProject(slug)
            setActiveTaskId(null)
            setViewing(null)
            setShowGuide(false)
            loaded.current.clear()
          }}
          onCreate={async (name) => {
            const created = await createProject(name)
            setProjects((all) => [...all, created])
            go()
            setProject(created.slug)
          }}
          canCreate={mayManageProjects}
          running={runningProjects}
          onOpen={refreshProjects}
        />
        </div>
        <nav className="side-menu" aria-label="Main menu">
          {menuItem('🏠', 'Home', view === 'home', () => showView('home'))}
          {hasPackages && menuItem('📚', 'Library', view === 'library', () => showView('library'))}
          {enabledSkills.includes('power') && menuItem('💡', 'Ideas', view === 'ideas', () => showView('ideas'))}
          {menuItem('🕸', 'Task graph', view === 'graph', () => showView('graph'))}
          {menuItem('🧬', 'Lineage', view === 'lineage', () => showView('lineage'))}
          {menuItem('🧠', 'Knowledge graph', view === 'kg', () => showView('kg'))}
          {menuItem('📖', 'Guide', showGuide, () => showPane('guide'))}
          <button
            className={`menu-item ${view === 'chat' ? 'on' : ''}`}
            aria-expanded={chatOpen}
            onClick={() => {
              const covered = !viewport.wide && sideOpen
              if (view === 'chat' && !covered) return pickChatOpen(!chatOpen)
              go()
              leavePanes()
              setView('chat')
              pickChatOpen(true)
            }}
          >
            <span className="menu-icon" aria-hidden="true">💬</span>
            <span className="menu-label">Chat</span>
            <span className="menu-chevron" aria-hidden="true">{chatOpen ? '▾' : '▸'}</span>
          </button>
          {chatOpen && (
        <div className="thread-list">
        <button className="thread-new" onClick={() => void newThread()}>＋ New thread</button>
          {(() => {
            const design = [...threads.filter((t) => t.kind === 'main'), ...threads.filter((t) => t.kind === 'project_design')]
            const chats = threads.filter((t) => t.kind === 'chat')
            const row = (thread: ThreadSummary) => (
              <div key={thread.id} className={`thread-row ${thread.id === threadId ? 'on' : ''}`}>
                <button
                  className="thread-open"
                  title={[thread.skill, thread.taskIds.length > 0 && `${thread.taskIds.length} tasks`, thread.costUsd && `$${thread.costUsd.toFixed(2)}`].filter(Boolean).join(' · ') || undefined}
                  onClick={() => {
                    go()
                    leavePanes()
                    setThreadId(thread.id)
                    setDrawerOpen(false)
                    setActiveTaskId(null)
                    setViewing(null)
                    setView('chat')
                  }}
                >
                  <span className="thread-title">
                    {thread.kind === 'project_design' && (
                      <span className="thread-icon" title="Project design">◈</span>
                    )}
                    {thread.kind === 'main' && <span className="thread-icon" title="Post anything here">⌂</span>}
                    {thread.title}
                  </span>
                  <span className="thread-meta">
                    {new Date(thread.updatedAt * 1000).toLocaleDateString(undefined, { month: 'short', day: 'numeric' })}
                  </span>
                </button>
                {/* The design thread is the project's own conversation; it is
                    not something to delete by accident. */}
                {thread.kind === 'chat' && (
                  <button
                    className="icon-btn small"
                    aria-label={`Hide ${thread.title}`}
                    title="Hide this thread"
                    onClick={() => setConfirmHide(thread)}
                  >
                    ✕
                  </button>
                )}
              </div>
            )
            return (
              <>
                {design.map(row)}
                {design.length > 0 && chats.length > 0 && <hr className="thread-divider" />}
                {chats.map(row)}
              </>
            )
          })()}
        </div>
          )}
          {menuItem('📺', 'Review feed', view === 'feed', () => showView('feed'))}
          <hr className="thread-divider" aria-hidden="true" />
          {menuItem('💰', 'Cost dashboard', showCosts, () => showPane('costs'))}
          {mayManageSkills && menuItem('🧩', 'Skills', showSkills, () => showPane('skills'))}
          {me?.user && can(me.user, 'manage_users') &&
            menuItem('👥', 'Users and access', showUsers, () => showPane('users'))}
          {me?.user?.username && menuItem('🔑', 'Change my password', false, () => setShowPassword(true))}
          {me?.user && menuItem(
            '🚪',
            // Who is signed in, and their actual role: there are four.
            <>Sign out<small>{me.user.username ? `@${me.user.username}` : me.user.email} · {me.user.role ?? 'no role'}</small></>,
            false,
            () => void logout().then(() => location.reload()),
          )}
        </nav>

        <footer className="side-foot">
          <SettingsMenu
            autoApprove={state.autoApprove}
            project={project}
            onAutoApprove={(enabled) => {
              // Optimistic: the server echoes the change back over the stream.
              dispatch({ type: 'autoApprove', enabled })
              setAutoApprove(enabled).catch((err: Error) => {
                dispatch({ type: 'autoApprove', enabled: !enabled })
                setFatal(err.message)
              })
            }}
          />
        {health && (
          <div className="health">
            <span className={`chip ${state.connected ? '' : 'warn'}`}>
              {state.connected ? 'live' : 'reconnecting'}
            </span>
            <span className="chip">{health.model}</span>
            {!health.authenticated && <span className="chip warn">no API key</span>}
            {!health.manim && <span className="chip warn">no manim</span>}
          </div>
        )}
        </footer>
      </aside>

      {drawerOpen && <div className="scrim" onClick={() => setDrawerOpen(false)} />}
      {sideOpen && (
        <button className="icon-btn close-sides" onClick={closeSides} title="Close the side panes" aria-label="Close the side panes">
          ✕
        </button>
      )}
      <NotificationsButton notices={notices} onOpen={openNotice} />

      <main className="main">
        <header className="topbar">
        <span className="topbar-title">
          {VIEWS.find((v) => v.key === view && v.key !== 'chat')?.label ??
            threads.find((t) => t.id === threadId)?.title ??
            'dex'}
        </span>
        </header>

        {(view === 'library' || view === 'ideas') && project ? (
          <Suspense fallback={<p className="muted" style={{ padding: 16 }}>Loading library…</p>}>
            <PackageLibrary
              key={`${project}:${view}`}
              project={project}
              side={view === 'ideas' ? 'ideas' : 'assets'}
              liveTags={view === 'library' ? state.tags[project] : undefined}
              liveSizes={view === 'library' ? state.sizes[project] : undefined}
              onOpen={openViewer}
              openPath={viewing?.kind === 'asset' ? viewing.path : undefined}
            />
          </Suspense>
        ) : view === 'graph' && project ? (
            <TaskGraph
              project={project}
              changes={graphChanges}
              activeTaskId={activeTaskId}
              onOpenTask={(node) => {
                // The task's run opens beside the graph, which stays; its
                // thread becomes the current one, for when the chat is next shown.
                go()
                setViewing(null)
                if (node.threadId) setThreadId(node.threadId)
                setActiveTaskId(node.id)
              }}
              onOpenRequest={(node) => {
                // A request opens its thread: the request, its plan and the tasks it started.
                go()
                setViewing(null)
                setActiveTaskId(null)
                if (node.threadId) setThreadId(node.threadId)
                setView('chat')
              }}
            />
        ) : view === 'lineage' && project ? (
            <LineageView
              project={project}
              onOpenTask={(node) => {
                go()
                setViewing(null)
                if (node.threadId) setThreadId(node.threadId)
                setActiveTaskId(node.id)
              }}
            />
        ) : view === 'kg' && project ? (
            <KnowledgeGraph project={project} load={getKnowledgeGraph} />
        ) : view === 'home' ? (
          <div className="home">
            <div className="home-card">
              <h1>What should dex do?</h1>
              <Composer
                placeholder="Ask for anything. dex works out where it goes."
                project={project ?? undefined}
                disabled={planning || !mainThread || !mayRun}
                onSend={(text, uploads) => {
                  if (!mainThread) return
                  // The answer is in the chat, so go there while it comes.
                  go()
                  setThreadId(mainThread.id)
                  setView('chat')
                  void send(text, uploads, mainThread.id)
                }}
              />
            </div>
          </div>
        ) : view === 'feed' ? (
          <Suspense fallback={<p className="muted" style={{ padding: 16 }}>Loading feed…</p>}>
            <Feed key={project ?? 'none'} project={project ?? undefined} onOpen={openViewer} />
          </Suspense>
        ) : (
          <>
        {/* Which skill's work this thread holds: routing and tasks follow it. */}
        {openThread?.kind === 'chat' && mayDesign && enabledSkills.length > 0 && (
          <label className="thread-tie">
            Skill
            <select
              value={openThread.skill ?? ''}
              onChange={(e) => {
                void tieThread(openThread.id, e.target.value || null).then(() => refreshThreads())
              }}
            >
              <option value="">None</option>
              {enabledSkills.map((name) => <option key={name} value={name}>{name}</option>)}
            </select>
          </label>
        )}
        {threadError && (
          <div className="load-error">
            Could not load this conversation: {threadError}
            <button className="ghost-btn small" onClick={() => setThreadId((id) => id)}>
              Retry
            </button>
          </div>
        )}

        <Chat
          messages={messages}
          threadId={threadId}
          tasks={state.tasks}
          busy={planning}
          onConfirm={(tasks) => void confirm(tasks)}
          // An archived task leaves the thread entirely and a restart resets
          // its row, neither of which the event stream can express as a patch.
          onActed={() => {
            if (threadId) void loadThread(threadId)
          }}
          onOpenTask={(id) => {
            go()
            setActiveTaskId(id)
            setViewing(null)
          }}
          onOpenThread={setThreadId}
          onOpenSource={(name, anchor) => {
            // The same pane the activity and the assets use.
            //
            // The *thread's* project, not the picker's. The server filed the
            // upload under the project the thread belongs to, so reading it
            // back under whatever is selected now would look in the wrong
            // directory the moment the two differ.
            go()
            setActiveTaskId(null)
            const owner = threads.find((t) => t.id === threadId)?.project
            setViewing({
              kind: 'source', project: owner ?? project ?? '', name, anchor,
            })
          }}
          activeTaskId={activeTaskId ?? undefined}
        />
          </>
        )}

        {view === 'chat' && (
          <Composer
            onSend={(text, uploads) => void send(text, uploads)}
            project={project ?? undefined}
            // Which capability this needs depends on the thread, exactly as it
            // does on the server: speaking in a design thread rewrites the
            // guide and authors widgets, speaking in a chat thread queues
            // tasks. A viewer can open either and send in neither.
            disabled={
              planning ||
              !threadId ||
              !(threads.find((x) => x.id === threadId)?.kind === 'project_design'
                ? mayDesign
                : mayRun)
            }
          />
        )}
      </main>

      {activeTask && (
        <TaskPanel
          view={activeTask}
          onOpen={openViewer}
          openPath={viewing?.kind === 'asset' ? viewing.path : undefined}
          onBack={() => back(() => setActiveTaskId(null))}
          tab={taskTab}
          onTab={(tab) => setChosenTab({ task: activeTask.task.id, tab })}
          onOpenSubtask={(id) => {
            // A step back returns from: that task, on its own Subtasks tab. One
            // not in the task map yet is fetched by the effect that loads it.
            go()
            setChosenTab({ task: id, tab: 'subtasks' })
            setActiveTaskId(id)
            setViewing(null)
          }}
          onOpenLineage={(id) => {
            // A step back returns from: that task, on its own Lineage tab.
            go()
            setChosenTab({ task: id, tab: 'lineage' })
            setActiveTaskId(id)
            setViewing(null)
          }}
          onQueued={(taskId, messages) => dispatch({ type: 'queued', taskId, messages })}
          onRouted={followRouted}
          onTasks={(tasks) => dispatch({ type: 'tasks', tasks })}
          onStarted={(task) => {
            dispatch({ type: 'tasks', tasks: [task] })
            go()
            setActiveTaskId(task.id)
            setViewing(null)
          }}
        />
      )}

      {viewing && !showCosts && !showGuide && !showUsers && !showSkills && (
        <Suspense fallback={null}>
          <Viewer
            target={viewing}
            onClose={() => {
              go()
              setViewing(null)
            }}
            // Back through every step that led here (package → asset → …),
            // then out of the viewer.
            onBack={() => back(() => setViewing(null))}
            onOpen={openViewer}
            activity={(id) => (
              <PackageActivity
                taskId={id}
                view={state.tasks[id]}
                onShow={setPackageTaskId}
              >
                {(view) => (
                  <TaskPanel
                    embedded
                    view={view}
                    onOpen={openViewer}
                    onBack={() => {}}
                    onQueued={(taskId, messages) => dispatch({ type: 'queued', taskId, messages })}
                    onRouted={followRouted}
                    onTasks={(tasks) => dispatch({ type: 'tasks', tasks })}
                    // A resume or re-run is the package's newest run now, so
                    // the tab follows it rather than the attempt it replaced.
                    onStarted={(task) => {
                      dispatch({ type: 'tasks', tasks: [task] })
                      setViewing((current) =>
                        current?.kind === 'package' ? { ...current, taskId: task.id } : current,
                      )
                    }}
                  />
                )}
              </PackageActivity>
            )}
          />
        </Suspense>
      )}

      {confirmHide && (
        <div className="modal-scrim" onClick={() => setConfirmHide(null)}>
          <div
            className="modal"
            role="dialog"
            aria-modal="true"
            aria-labelledby="confirm-hide-title"
            onClick={(e) => e.stopPropagation()}
          >
            <h2 id="confirm-hide-title">Hide this thread?</h2>
            <p className="muted small">
              <strong>{confirmHide.title}</strong> will be taken out of the list. Nothing
              is deleted — its messages and its {confirmHide.taskIds.length} task
              {confirmHide.taskIds.length === 1 ? '' : 's'} stay exactly where they are.
            </p>
            <div className="modal-actions">
              <button className="ghost-btn" onClick={() => setConfirmHide(null)}>
                Cancel
              </button>
              <button
                className="ghost-btn accent"
                onClick={() => void hideThread(confirmHide.id)}
              >
                Hide
              </button>
            </div>
          </div>
        </div>
      )}

      {showGuide && project && (
        <Suspense fallback={null}>
          <GuideEditor
            project={project}
            onClose={() => {
              go()
              setShowGuide(false)
            }}
            onBack={() => back(() => setShowGuide(false))}
          />
        </Suspense>
      )}

      {showCosts && (
        <Suspense fallback={null}>
          <CostDashboard
            onClose={() => {
              go()
              setShowCosts(false)
            }}
            onBack={() => back(() => setShowCosts(false))}
            onOpenTask={(id) => {
              // The task's own view, as a step: back returns to the dashboard
              // as it was, slice and page included.
              go()
              setShowCosts(false)
              setViewing(null)
              setActiveTaskId(id)
            }}
          />
        </Suspense>
      )}
      {/* Only reachable for an admin, and gated again here: a caller without
          the capability would see an empty list anyway, because the endpoint
          refuses them. */}
      {showUsers && can(me.user, 'manage_users') && (
        <UserAdmin
          projects={projects}
          me={me.user}
          onClose={() => back(() => setShowUsers(false))}
        />
      )}
      {/* Gated the same way and for the same reason: the endpoint refuses a
          caller without the capability, so this only avoids rendering a pane
          that would come back empty. */}
      {showSkills && mayManageSkills && (
        <Suspense fallback={null}>
          <SkillAdmin
            projects={projects}
            onClose={() => back(() => setShowSkills(false))}
          />
        </Suspense>
      )}
      {showPassword && (
        <ChangePassword
          user={me.user}
          // Chosen, not forced: this one closes rather than reloading, because
          // nothing else about the session has changed.
          voluntary
          onChanged={() => setShowPassword(false)}
          onCancel={() => setShowPassword(false)}
          onSignedOut={() => location.reload()}
        />
      )}
    </div>
  )
}

/**
 * A Library package's Activity tab: says which task it shows, so the app loads
 * that task and its history, and stops saying so when the tab closes.
 */
function PackageActivity({
  taskId,
  view,
  onShow,
  children,
}: {
  taskId: string
  view: TaskView | undefined
  onShow: (taskId: string | null) => void
  children: (view: TaskView) => ReactNode
}) {
  useEffect(() => {
    onShow(taskId)
    return () => onShow(null)
  }, [taskId, onShow])
  return view ? <>{children(view)}</> : <p className="muted small" style={{ padding: 16 }}>Loading activity…</p>
}
