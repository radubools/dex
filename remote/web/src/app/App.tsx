import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { AssetView, FileGroups, WidgetSlideshow } from '../../../../web/src/components/Viewer'
import { ROOT, setFiles } from './viewers/api'
import type React from 'react'
import type { User } from 'firebase/auth'
import DOMPurify from 'dompurify'
import { marked } from 'marked'
import type { Profile } from '../firebase'
import {
  answer, eventsOf, fetchFile, followUp, myProjects, stopTask, myRequests, served, signOutNow, submit, tasksOf, uploadAttachment,
  type Attachment, type Project, type Question, type Request, type Task, type TaskEvent, type TaskFile,
} from './data'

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

/** Mounted by the shell once it has checked this person is authorised. */
export function App({ user, profile, pollSeconds }: { user: User; profile: Profile; pollSeconds: number }) {
  return <Signed user={user} profile={profile} pollSeconds={pollSeconds} />
}

function Signed({ user, profile, pollSeconds }: { user: User; profile: Profile; pollSeconds: number }) {
  const [projects, setProjects] = useState<Project[] | null>(null)
  const [error, setError] = useState('')
  const [chosen, setChosen] = useState<string>(() => localStorage.getItem('dex-remote-project') ?? '')
  const [taskId, setTaskId] = useState<string | null>(null)

  usePoll(async () => {
    try {
      setProjects(await myProjects(profile))
      setError('')
    } catch (e) {
      setError(String((e as Error).message ?? e))
    }
  }, pollSeconds * 4, [user.uid])

  const project = projects?.find((p) => p.slug === chosen) ?? projects?.[0]
  useEffect(() => {
    if (project) try { localStorage.setItem('dex-remote-project', project.slug) } catch { /* fine */ }
  }, [project?.slug])

  return (
    <div className="shell">
      <header className="top">
        <span className="brand">dex</span>
        {/* Only the projects this person is authorised for (users/<email> in
            Firebase); the list, the tasks and every request follow the choice. */}
        {projects && projects.length > 0 && (
          <label className="project-pick">
            <span className="muted small">Project</span>
            <select value={project?.slug ?? ''} onChange={(e) => { setChosen(e.target.value); setTaskId(null) }}>
              {projects.map((p) => <option key={p.slug} value={p.slug}>{p.name}</option>)}
            </select>
          </label>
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
              or none is served by a dex at the moment. Ask the operator.
            </p>
          </div>
        </div>
      )}
      {project && (
        <ProjectView
          key={project.slug} project={project} user={user} pollSeconds={pollSeconds}
          taskId={taskId} setTaskId={setTaskId}
        />
      )}
    </div>
  )
}

function ProjectView({ project, user, pollSeconds, taskId, setTaskId }: {
  project: Project; user: User; pollSeconds: number
  taskId: string | null; setTaskId: (id: string | null) => void
}) {
  const [tasks, setTasks] = useState<Task[] | null>(null)
  const [requests, setRequests] = useState<Request[]>([])
  /** Sent from this page and not yet seen by any dex. */
  const [sent, setSent] = useState<{ id: string; title: string; at: number }[]>([])
  const [error, setError] = useState('')

  const newest = useRef<Task['updatedAt']>(undefined)
  const polls = useRef(0)
  const refresh = useCallback(async () => {
    try {
      // Changes only, after the first load; a full reload every 40 polls
      // (10 minutes) picks up anything the incremental reads missed.
      const full = !newest.current || polls.current++ % 40 === 0
      const [t, r] = await Promise.all([
        tasksOf(project.slug, full ? undefined : newest.current),
        sent.length || full ? myRequests(project.slug, user) : Promise.resolve(null),
      ])
      for (const task of t) {
        if (task.updatedAt && (!newest.current || task.updatedAt.toMillis() > newest.current.toMillis())) {
          newest.current = task.updatedAt
        }
      }
      setTasks((old) => {
        if (full || !old) return t
        const changed = new Map(t.map((x) => [x.id, x]))
        const kept = old.map((x) => changed.get(x.id) ?? x)
        const added = t.filter((x) => !old.some((o) => o.id === x.id))
        return [...added, ...kept].sort((a, b) => (b.createdAt?.toMillis() ?? 0) - (a.createdAt?.toMillis() ?? 0))
      })
      if (!r) return
      setRequests(r)
      setSent((s) => s.filter((x) => !r.some((q) => q.id === x.id)))
      setError('')
    } catch (e) {
      setError(String((e as Error).message ?? e))
    }
  }, [project.slug, user, sent.length])
  usePoll(refresh, pollSeconds, [refresh])

  const machines = served(project)
  const task = tasks?.find((t) => t.id === taskId) ?? null
  const rejected = requests.filter((r) => r.status === 'rejected')
  const columns = useRef<HTMLDivElement>(null)
  const [split, setSplit] = useSplit()

  return (
    <div ref={columns} className={`columns ${task ? 'has-detail' : ''}`} style={{ '--split': split } as React.CSSProperties}>
      <section className="list">
        <div className="served small">
          <span className={`dot ${machines ? 'on' : ''}`} />
          {machines ? <>Served by {machines}</> : <>No dex is polling this project right now; requests wait in the queue for up to 7 days.</>}
        </div>
        {project.description && <p className="muted small">{project.description}</p>}
        <Composer key={project.slug} project={project} user={user} onSent={(id, title) => { setSent((s) => [{ id, title, at: Date.now() }, ...s]); void refresh() }} />
        {error && <p className="error small">{error}</p>}
        <ul className="tasks">
          {sent.map((s) => (
            <li key={s.id} className="task pending">
              <div className="task-title">{s.title || 'Untitled'}</div>
              <div className="task-meta small muted"><span className="chip">sent</span> waiting for a dex to pick it up · {ago(s.at)}</div>
            </li>
          ))}
          {rejected.map((r) => (
            <li key={r.id} className="task rejected">
              <div className="task-title">{r.title || 'Untitled'}</div>
              <div className="task-meta small"><span className="chip failed">refused</span> <span className="muted">{r.reason}</span></div>
            </li>
          ))}
          {tasks?.map((t) => (
            <li key={t.id} className={`task ${t.id === taskId ? 'on' : ''}`}>
              <button className="task-btn" onClick={() => setTaskId(t.id === taskId ? null : t.id)}>
                <div className="task-title">{t.title}</div>
                <div className="task-meta small muted">
                  <span className={`chip ${t.state}`}>{STATE_LABEL[t.state] ?? t.state}</span>
                  {ACTIVE.has(t.state) && t.activity ? <span className="activity">{t.activity}</span> : null}
                  <span>{t.email.split('@')[0]} · {ago(t.createdAt?.toMillis())}</span>
                  {t.files?.length ? <span>{t.files.length} file{t.files.length === 1 ? '' : 's'}</span> : null}
                </div>
              </button>
            </li>
          ))}
          {tasks?.length === 0 && sent.length === 0 && <li className="muted small empty">No tasks yet. Describe one above.</li>}
        </ul>
      </section>
      {task && <Divider split={split} onSplit={setSplit} columns={columns} />}
      {task && <TaskView key={task.id} task={task} pollSeconds={pollSeconds} onClose={() => setTaskId(null)} />}
    </div>
  )
}

const SPLIT_KEY = 'dex-remote-split'
const clampSplit = (x: number) => Math.min(0.8, Math.max(0.2, x))

/** Where the list/task divider was left, remembered in this browser only. */
function useSplit(): [number, (x: number) => void] {
  const [split, set] = useState(() => {
    try {
      const saved = Number(localStorage.getItem(SPLIT_KEY))
      return saved ? clampSplit(saved) : 0.5
    } catch {
      return 0.5
    }
  })
  const update = useCallback((x: number) => {
    const next = clampSplit(x)
    set(next)
    try { localStorage.setItem(SPLIT_KEY, String(next)) } catch { /* private window: just not remembered */ }
  }, [])
  return [split, update]
}

/** The line between the task list and the open task, on a wide screen: drag
 *  it, or focus it and use the arrow keys; a double click puts it back in the
 *  middle. Pointer capture keeps the drag going over a widget's frame. */
function Divider({ split, onSplit, columns }: {
  split: number; onSplit: (x: number) => void; columns: React.RefObject<HTMLDivElement | null>
}) {
  // The latest value, for key repeats that arrive before a re-render.
  const current = useRef(split)
  current.current = split
  const nudge = (step: number) => {
    current.current = clampSplit(current.current + step)
    onSplit(current.current)
  }
  const move = (clientX: number) => {
    const box = columns.current?.getBoundingClientRect()
    if (box && box.width) onSplit((clientX - box.left) / box.width)
  }
  return (
    <div
      className="divider"
      role="separator"
      aria-orientation="vertical"
      aria-valuemin={20}
      aria-valuemax={80}
      aria-valuenow={Math.round(split * 100)}
      aria-label="Resize the task list"
      tabIndex={0}
      onPointerDown={(e) => {
        e.preventDefault()
        e.currentTarget.setPointerCapture(e.pointerId)
        document.body.classList.add('resizing')
      }}
      onPointerMove={(e) => { if (e.currentTarget.hasPointerCapture(e.pointerId)) move(e.clientX) }}
      onPointerUp={(e) => {
        e.currentTarget.releasePointerCapture(e.pointerId)
        document.body.classList.remove('resizing')
      }}
      onLostPointerCapture={() => document.body.classList.remove('resizing')}
      onDoubleClick={() => onSplit(0.5)}
      onKeyDown={(e) => {
        if (e.key === 'ArrowLeft') { e.preventDefault(); nudge(-0.02) }
        if (e.key === 'ArrowRight') { e.preventDefault(); nudge(0.02) }
      }}
    />
  )
}

/** A file picked in the composer: uploaded at once, sent by id. */
type Picked = { key: number; file: File; fraction: number; attachment?: Attachment; error?: string }

let pickedKeys = 0

/** A message with attachments: files upload to the bucket as soon as they
 *  are picked or dropped, and Send waits for them. The new-task composer and
 *  a task's follow-up box are both this. */
function MessageBox({ slug, placeholder, rows = 4, className = '', chat = false, extra, onSend }: {
  slug: string
  placeholder: string
  rows?: number
  className?: string
  /** One line that grows as it is typed into, icons for Attach and Send, and
   *  Enter sends (Shift+Enter, or Enter on a touch keyboard, is a new line). */
  chat?: boolean
  /** More buttons beside Send, in a chat line. */
  extra?: React.ReactNode
  onSend: (text: string, attachments: Attachment[]) => Promise<void>
}) {
  const [text, setText] = useState('')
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
      setText(''); setPicked([])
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
            onChange={(e) => setText(e.target.value)}
            onKeyDown={(e) => {
              if (e.key !== 'Enter' || e.nativeEvent.isComposing) return
              if (e.metaKey || e.ctrlKey || (!e.shiftKey && !touch)) { e.preventDefault(); void send() }
            }} />
          {extra}
          <button className="primary icon" onClick={() => void send()} disabled={!text.trim() || !!busy || pending}
            aria-label="Send" title={pending ? 'Waiting for uploads' : 'Send'}>
            <svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true" fill="none" stroke="currentColor"
              strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round">
              <path d="M12 19V5" /><path d="m5 12 7-7 7 7" />
            </svg>
          </button>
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
        rows={rows} onChange={(e) => setText(e.target.value)}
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
      placeholder={`What should dex do in ${project.name}?`}
      onSend={async (text, attachments) => {
        // No title: dex names the task from the request, as it does locally.
        const id = await submit(project.slug, '', text, attachments)
        onSent(id, text.split('\n')[0].slice(0, 80))
      }}
    />
  )
}

/** Stops the task (every unfinished attempt), like dex's own Stop: asks
 *  first, then publishes {kind: stop, taskId} for the dex that runs it. */
function StopButton({ task }: { task: Task }) {
  const [stopping, setStopping] = useState(false)
  const [error, setError] = useState('')
  const running = ACTIVE.has(task.state)
  useEffect(() => { if (!running) setStopping(false) }, [running])
  const stop = async () => {
    if (!window.confirm('Stop this task? dex cancels what it is doing.')) return
    setError('')
    setStopping(true)
    try {
      await stopTask(task.project, task.id)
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
function FollowUp({ task }: { task: Task }) {
  const [sent, setSent] = useState(false)
  useEffect(() => {
    if (!sent) return
    const t = setTimeout(() => setSent(false), 8000)
    return () => clearTimeout(t)
  }, [sent])
  const running = ACTIVE.has(task.state)
  return (
    <footer className="follow-up">
      {sent && <p className="muted small">Sent. It shows in Activity once a dex takes it (within about 15 s).</p>}
      <MessageBox
        chat
        slug={task.project}
        extra={<StopButton task={task} />}
        placeholder={running ? 'Add to what dex is doing…' : 'Ask a follow-up…'}
        onSend={async (text, attachments) => {
          await followUp(task.project, task.id, text, attachments)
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

function TaskView({ task, pollSeconds, onClose }: { task: Task; pollSeconds: number; onClose: () => void }) {
  const [events, setEvents] = useState<TaskEvent[]>([])
  const [tab, setTab] = useState<Tab>('activity')
  // A tab is built the first time it is shown, then kept, with its place.
  const [shown, setShown] = useState<Set<Tab>>(() => new Set(['activity']))
  const open = (next: Tab) => { setTab(next); setShown((s) => new Set(s).add(next)) }
  const ready = usePackage(task)
  const last = useRef(0)
  const activity = useStickToBottom(tab === 'activity')

  usePoll(async () => {
    const fresh = await eventsOf(task.project, task.id, last.current)
    if (fresh.length) {
      last.current = fresh[fresh.length - 1].seq
      setEvents((e) => [...e, ...fresh])
    }
  }, pollSeconds, [task.id])

  // Each attempt's summary is a step of its own, in order, so a follow-up and
  // what it did come after the summary before it. The task's `summary` field
  // only stands in when no summary step has arrived (an older task).
  const steps = events
  const lateSummary = task.summary && !events.some((e) => e.kind === 'summary') ? task.summary : null
  const files = task.files ?? []

  return (
    <section className="detail">
      <header className="detail-bar">
        <span className={`chip ${task.state}`}>{STATE_LABEL[task.state] ?? task.state}</span>
        <span className="detail-title">{task.title}</span>
        <button className="ghost" onClick={onClose} aria-label="Close">✕</button>
      </header>
      <nav className="detail-tabs" role="tablist">
        {TABS.map(([id, label]) => (
          <button key={id} role="tab" aria-selected={tab === id} className={tab === id ? 'on' : ''} onClick={() => open(id)}>
            {label}{id === 'files' && files.length ? ` (${files.length})` : ''}
          </button>
        ))}
      </nav>
      {/* Each stays mounted once shown, so it keeps its scroll position (and
          Files its open file) across a switch. */}
      <div className="detail-pane" ref={activity.box} onScroll={activity.onScroll} hidden={tab !== 'activity'}>
        <div className="detail-body" ref={activity.content}>
          <p className="muted small">
            {task.email} · {task.createdAt?.toDate().toLocaleString()}{task.machine ? ` · on ${task.machine}` : ''}
            {task.attempts && task.attempts > 1 ? ` · attempt ${task.attempts}` : ''}
          </p>
          <details className="problem">
            <summary className="small muted">Request</summary>
            <pre>{task.problem}</pre>
            {task.attachments?.length ? (
              <p className="small muted">Attached: {task.attachments.map((a) => a.name).join(', ')}</p>
            ) : null}
          </details>
          <ol className="steps">
            {steps.map((e) => e.kind === 'summary' ? (
              <li key={e.id} className="step summary-step"><Summary text={e.text} /></li>
            ) : (
              <li key={e.id} className={`step ${e.kind}`}>
                <span className="when">{e.ts?.toDate().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })}</span>
                <span className="what">{e.text}</span>
              </li>
            ))}
            {steps.length === 0 && <li className="muted small">Nothing yet. This refreshes every {pollSeconds} s.</li>}
          </ol>
          {task.error && <p className="error">{task.error}</p>}
          {task.question && task.state === 'awaiting_input' && (
            <AnswerBox key={task.question.id} task={task} question={task.question} />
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
      <FollowUp task={task} />
    </section>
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

type Tab = 'activity' | 'preview' | 'files'
const TABS: [Tab, string][] = [['activity', 'Activity'], ['preview', 'Preview'], ['files', 'Files']]

/** Hands the task's uploaded files to dex's viewers (viewers/api.ts), under
 *  the made-up root `pkg/`; true once they have them. */
function usePackage(task: Task): boolean {
  const [ready, setReady] = useState(false)
  useLayoutEffect(() => {
    setFiles(task.files ?? [])
    setReady(true)
  }, [task.files])
  return ready
}

const inPackage = (files: TaskFile[]) => files.filter((f) => f.available).map((f) => `${ROOT}/${f.path}`)
const shortName = (path: string) => path.slice(ROOT.length + 1)
const EXPLANATION = /(^|\/)(explanation|SPEC|IDEAS)\.md$/

/** What the package is for, at a glance: every file a project widget opens,
 *  one at a time (dex's own slideshow), then its explanation. */
function Preview({ files }: { files: TaskFile[] }) {
  const paths = inPackage(files)
  const [slides, setSlides] = useState(0)
  const explanation = paths.find((p) => EXPLANATION.test(shortName(p)))
  return (
    <div className="dex-viewer remote-viewer preview">
      <div className="viewer-body">
        <WidgetSlideshow paths={paths} label={shortName} onCount={setSlides} />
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
function FileBrowser({ files }: { files: TaskFile[] }) {
  const [opened, setOpened] = useState<string | null>(null)
  const paths = inPackage(files)
  const waiting = files.length - paths.length
  const file = opened ? files.find((f) => `${ROOT}/${f.path}` === opened) : undefined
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
        {paths.length > 0 && <FileGroups files={paths} label={shortName} onOpen={setOpened} />}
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

function AnswerBox({ task, question }: { task: Task; question: Question }) {
  const [text, setText] = useState('')
  const [state, setState] = useState<'idle' | 'sending' | 'sent'>('idle')
  const [error, setError] = useState('')
  const send = async (value: string) => {
    if (!value.trim() || state === 'sending') return
    setState('sending')
    setError('')
    try {
      await answer(task.project, task.id, question.id, value.trim())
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
              onChange={(e) => setText(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter') void send(text) }} />
            <button className="primary" disabled={!text.trim() || state === 'sending'} onClick={() => void send(text)}>Answer</button>
          </div>
        </>
      )}
      {error && <p className="error small">{error}</p>}
    </div>
  )
}
