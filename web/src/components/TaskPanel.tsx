import { Suspense, lazy, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import {
  actOnSubtree, answerQuestion, cancelTask, decideTodo, getFamily, getTask, getTaskLineageGraph, getTaskMessages, prioritizeTask, readAsset,
  rerunTask, resolveApproval, resumeTask, sendTaskMessage,
} from '../api'
import type { SubtreeCounts } from '../api'
import { formatContextTokens } from '../contextTokens'
import { WINDOW_S, formatRate, proxyRates, windowRates } from '../throughput'
import { isLocal } from '../machine'
import { progressOf, type FeedItem, type TaskView } from '../store'
import type { Routed, SourceAnchor, Task, TaskGraph, TaskMessage, TaskState } from '../types'

/** States in which the agent has not finished with this task. */
const WORKING_STATES = new Set<TaskState>(['queued', 'running', 'awaiting_input', 'paused', 'blocked'])
import { Attachments, namesOf, type Attached } from './Attachments'
import { ErrorNote } from './ErrorNote'
import { MachineButton } from './MachineButton'
import { makerOf } from '../makers'
import { Prose } from './Prose'
import { AssetExplorer } from './AssetExplorer'
import type { ViewerTarget } from './Viewer'
import { hrefWith, type TaskTab } from '../navigation'
import { FamilyGraph } from './TaskGraph'
import { LineageToggle, useLineageShown } from '../LineageToggle'

// Mermaid and marked are large; only a todo's spec needs them here.
const Markdown = lazy(() => import('./Markdown').then((m) => ({ default: m.Markdown })))

type Tab = TaskTab

/** Everything about one running or finished task. */
export function TaskPanel({
  view,
  onOpen,
  openPath,
  onBack,
  onStarted,
  onQueued,
  onTasks,
  onRouted,
  tab: shownTab,
  onTab,
  onOpenSubtask,
  onOpenLineage,
  embedded = false,
}: {
  /** The tab to show, when the app keeps it (it is part of the navigation history). */
  tab?: Tab
  onTab?: (tab: Tab) => void
  /** A box of the Subtasks tab's graph: open that task, on its own Subtasks tab. */
  onOpenSubtask?: (taskId: string) => void
  /** A box of the Lineage tab's graph: open that task, on its own Lineage tab. */
  onOpenLineage?: (taskId: string) => void
  /** The message was other work, and dex took it to a thread or task. */
  onRouted?: (routed: Routed) => void
  view: TaskView
  onOpen: (target: ViewerTarget) => void
  openPath?: string
  /** Pops one level of the mobile navigation stack. */
  onBack: () => void
  /** Called with the new task when this one is resumed or re-run. */
  onStarted: (task: Task) => void
  /** Refreshed queue of follow-up notes for this task. */
  onQueued: (taskId: string, messages: TaskMessage[]) => void
  /** Tasks the server changed (a prioritize moves this one and those under it). */
  onTasks?: (tasks: Task[]) => void
  /**
   * Inside a Library package's Activity tab: the activity and its note box
   * only. The package view above it already names the package and lists its
   * files, so the header and the Files tab would repeat it.
   */
  embedded?: boolean
}) {
  const [ownTab, setOwnTab] = useState<Tab>('activity')
  /** Stop was pressed and waits for the reader's yes. */
  const [confirmStop, setConfirmStop] = useState(false)
  const tab: Tab = embedded ? 'activity' : shownTab ?? ownTab
  const setTab = (next: Tab) => (onTab ? onTab(next) : setOwnTab(next))
  /** A file the summary names: the Files tab, with the file open in the viewer (one step back returns). */
  const openFile = (path: string) => {
    setTab('files')
    onOpen({ kind: 'asset', path })
  }
  // What this task started: read when it opens, and again whenever the tab is
  // shown and every so often while it is (its children's states move on).
  const taskId = view.task.id
  const [loadedFamily, setFamily] = useState<{ for: string; graph: TaskGraph; subtree: SubtreeCounts | null } | null>(null)
  const [subtasksError, setSubtasksError] = useState<string | null>(null)
  const family = loadedFamily?.for === taskId ? loadedFamily.graph : null
  // The task's lineage neighbourhood: read when the Lineage tab opens. Links
  // are added by tasks (add_lineage) and rarely move; one read per opening.
  const showLineage = useLineageShown()
  const [loadedLineage, setLineage] = useState<{ for: string; graph: TaskGraph } | null>(null)
  const [lineageError, setLineageError] = useState<string | null>(null)
  const lineageGraph = loadedLineage?.for === taskId ? loadedLineage.graph : null
  // The task and everything under it: whether pausing or resuming all of it applies.
  const subtree = loadedFamily?.for === taskId ? loadedFamily.subtree : null
  const [subtreeBusy, setSubtreeBusy] = useState(false)
  const loadFamily = useCallback(() => getFamily(taskId)
    .then((g) => setFamily({ for: taskId, graph: { project: '', nodes: g.nodes, edges: g.edges }, subtree: g.subtree })),
  [taskId])
  // The tasks this one started itself, for the tab's count.
  const started = family?.edges.filter((e) => e.from === taskId && e.kind === 'started').length ?? 0
  useEffect(() => {
    if (embedded) return
    let live = true
    const load = () => getFamily(taskId)
      .then((g) => live && (setFamily({ for: taskId, graph: { project: '', nodes: g.nodes, edges: g.edges }, subtree: g.subtree }), setSubtasksError(null)))
      .catch((e: Error) => live && setSubtasksError(e.message))
    void load()
    const timer = tab === 'subtasks' ? setInterval(load, 15_000) : undefined
    return () => { live = false; if (timer) clearInterval(timer) }
    // The task's own state is in the counts too: read them again when it moves.
  }, [taskId, tab, embedded, view.task.state])
  useEffect(() => {
    if (embedded || tab !== 'lineage' || loadedLineage?.for === taskId) return
    let live = true
    getTaskLineageGraph(taskId)
      .then((g) => live && (setLineage({ for: taskId, graph: g }), setLineageError(null)))
      .catch((e: Error) => live && setLineageError(e.message))
    return () => { live = false }
  }, [taskId, tab, embedded, loadedLineage])
  const onSubtree = async (action: 'pause' | 'resume') => {
    setSubtreeBusy(true)
    try {
      const r = await actOnSubtree(taskId, action)
      setFamily((f) => (f && f.for === taskId ? { ...f, subtree: r.subtree } : f))
      setSubtasksError(null)
      await loadFamily()
    } catch (e) {
      setSubtasksError((e as Error).message)
    } finally {
      setSubtreeBusy(false)
    }
  }
  const [busy, setBusy] = useState(false)
  const body = useRef<HTMLDivElement>(null)
  const feedBox = useRef<HTMLDivElement>(null)
  const { task } = view
  const { pct, label } = progressOf(view)
  // Anything terminal has nothing left to stop. A
  // paused task is still live: dex will start it again by itself.
  const live = !['succeeded', 'failed', 'cancelled'].includes(task.state)
  const maker = makerOf(task.model)
  // A local model's token stats are what the model router counted for this task's
  // own requests (a `proxy_stats` event): the server's counts, where the agent's
  // reports of them add up wrong (a task once showed a 4-billion-token context and
  // 500k tokens a second). A cloud model's stats stay the task's own.
  const local = isLocal(task.model)
  const fromProxy = local ? proxyRates(view.proxy) : null
  // Tokens per second over the minute up to the task's latest timed call: it
  // stays on the task between calls (a local model can take minutes on one)
  // and after it ends, and changes only when another call is timed.
  const latest = (view.speed ?? []).reduce((a, s) => Math.max(a, s.ts), 0)
  const speed = fromProxy ?? windowRates(view.speed, latest)
  // The context is the router's count of the latest request's prompt where there
  // is one: the window's size now, as the server saw it.
  const context = formatContextTokens(
    view.proxy && view.proxy.contextTokens > 0 ? view.proxy.contextTokens : task.contextTokens)

  // The activity opens at its end and stays there while it loads and grows
  // (its events arrive after the panel opens, and images and code blocks grow
  // it after that), until the reader scrolls up: from then on it stays where
  // they are, until they scroll back to the end or press ⤓.
  //
  // The scroller is moved directly rather than through scrollIntoView, which
  // scrolls every scrollable ancestor it needs to: with a streaming feed that
  // reached past the panel it would scroll the app shell itself, sliding the
  // panes out from under their own fixed children.
  const stuck = useRef(true)
  const [scrollable, setScrollable] = useState(false)
  const toEnd = useCallback(() => {
    const el = body.current
    if (el) el.scrollTop = el.scrollHeight
  }, [])
  const measure = useCallback(() => {
    const el = body.current
    setScrollable(!!el && el.scrollHeight > el.clientHeight + 4)
  }, [])
  useLayoutEffect(() => {
    // A proposal is there to be read, from the top of its spec; and only
    // Activity follows its end: Files and Subtasks open at the top and stay
    // wherever the reader puts them.
    stuck.current = tab === 'activity' && task.approval !== 'pending'
    if (stuck.current) toEnd()
    else if (body.current && tab !== 'subtasks') body.current.scrollTop = 0
  }, [task.id, tab, toEnd])
  useLayoutEffect(() => {
    if (stuck.current) toEnd()
    measure()
  }, [view.feed, view.queued, task.state, toEnd, measure])
  useEffect(() => {
    const box = feedBox.current, el = body.current
    if (!box || !el || typeof ResizeObserver === 'undefined') return
    const ro = new ResizeObserver(() => {
      if (stuck.current) toEnd()
      measure()
    })
    ro.observe(box)
    ro.observe(el)
    return () => ro.disconnect()
  }, [tab, task.id, toEnd, measure])
  const onScroll = () => {
    const el = body.current
    if (el) stuck.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80
  }
  const jump = (end: boolean) => {
    const el = body.current
    if (!el) return
    stuck.current = end
    el.scrollTo({ top: end ? el.scrollHeight : 0, behavior: 'smooth' })
  }

  return (
    <section className={`task-panel${embedded ? ' embedded' : ''}`}>
      {!embedded && (
      <header className="panel-head">
        <button className="back-btn" onClick={onBack} aria-label="Back">‹</button>
        <div className="panel-title">
          <span className={`state-dot ${task.state}`} />
          <span className="panel-name">{task.title}</span>
        </div>
      </header>
      )}

      <div className="progress" role="progressbar" aria-valuenow={Math.round(pct)}>
        <div className={`progress-fill ${task.state}`} style={{ width: `${pct}%` }} />
      </div>
      <div className="panel-meta">
        {/* Three rows: the state and what it is doing now (bold); the stats
            with the machine button; the model, the attempt and the buttons. */}
        <div className="meta-row panel-status">
        {/* Which run this is, since the package's name heads the pane. */}
        {embedded && <span className="embedded-title" title={task.title}>{task.title}</span>}
        <span className={`badge ${task.state}`}>{task.state.replace('_', ' ')}</span>
        <span className="panel-activity" title={label}>{label}</span>
        </div>
        <div className="meta-row panel-stats">
        <MachineButton model={task.model} machine={view.machine} speed={speed} />
        {task.turns != null && <span className="muted small">{task.turns} turns</span>}
        {context && (
          <span className="muted small context-tokens" title="Tokens in the context window after the latest model call">
            {context}{task.costUsd ? ' ·' : ''}
          </span>
        )}
        {(speed.in != null || speed.out != null) && (
          <span
            className="muted small throughput"
            title={fromProxy
              ? 'Counted by the model server for this task’s own requests: the tokens it read '
                + 'uncached and wrote, over the seconds each took'
              : `Tokens per second over the ${WINDOW_S} s up to the latest timed model call `
                + `(${new Date(latest * 1000).toLocaleTimeString()}): input read (uncached) and output written`}
          >
            in {formatRate(speed.in)} t/s · out {formatRate(speed.out)} t/s ·
          </span>
        )}
        {task.costUsd ? (
          <span className="muted small" title={task.costIsEstimate ? 'Running estimate at list price' : 'Reported by the agent'}>
            ${task.costUsd.toFixed(3)}
            {task.costIsEstimate ? '~' : ''}
          </span>
        ) : null}
        </div>
        <div className="meta-row panel-actions">
        {/* The maker's logo, then the model. */}
        {maker && <img className="model-logo" src={maker.logo} alt={maker.name} title={`Made by ${maker.name}`} />}
        {task.model && <span className="muted small">{task.model.replace('claude-', '')}</span>}
        {task.attempt > 1 && <span className="muted small">attempt {task.attempt}</span>}
        {(task.priority ?? 0) >= 2 && ['queued', 'paused', 'blocked'].includes(task.state) && (
          <span className="badge prioritized" title="Starts at the next free slot, before other queued work">⇡ next</span>
        )}
        {task.approval === 'pending' && (
          <span className="badge" title="An ideation task proposed this; it runs only if you approve it">needs approval</span>
        )}
        {task.approval === 'rejected' && <span className="badge">rejected</span>}
        {/* An ideation task's proposal. Either can be undone until it starts. */}
        {task.canApprove && (
          <button
            className="ghost-btn small accent"
            disabled={busy}
            onClick={() => {
              setBusy(true)
              decideTodo(task.id, 'approved').then((tasks) => onTasks?.(tasks)).finally(() => setBusy(false))
            }}
          >
            ✓ Approve
          </button>
        )}
        {task.canReject && (
          <button
            className="ghost-btn small"
            disabled={busy}
            onClick={() => {
              setBusy(true)
              decideTodo(task.id, 'rejected').then((tasks) => onTasks?.(tasks)).finally(() => setBusy(false))
            }}
          >
            ✕ Reject
          </button>
        )}
        {/* To the front of the queue, with every task under it in the graph
            (what it started, continued or waits on), so they run first. A todo
            becomes regular work, and never goes back to waiting. */}
        {task.canPrioritize && (
          <button
            className="ghost-btn small"
            disabled={busy}
            title={task.state === 'todo'
              ? 'Run this next as a regular task: it no longer waits for dex to be idle'
              : 'Run this next, and the tasks it waits on before it'}
            onClick={() => {
              setBusy(true)
              prioritizeTask(task.id).then((tasks) => onTasks?.(tasks)).finally(() => setBusy(false))
            }}
          >
            ⇡ Prioritize
          </button>
        )}
        {/* Red, and asks first: stopping ends the agent's run mid-step. */}
        {live && (
          <button className="ghost-btn small stop-btn" onClick={() => setConfirmStop(true)}>Stop</button>
        )}
        {/* Resume picks the package back up where it stopped; re-run starts a
            fresh one and leaves this output alone. */}
        {task.canResume && (
          <button
            className="ghost-btn small accent"
            disabled={busy}
            onClick={() => {
              setBusy(true)
              resumeTask(task.id).then(onStarted).finally(() => setBusy(false))
            }}
          >
            Resume
          </button>
        )}
        {task.canRerun && (
          <button
            className="ghost-btn small"
            disabled={busy}
            onClick={() => {
              setBusy(true)
              rerunTask(task.id).then(onStarted).finally(() => setBusy(false))
            }}
          >
            Re-run
          </button>
        )}
        </div>
      </div>

      {task.state === 'paused' && (
        <p className="muted small paused-note">
          Paused to give a chat priority. It carries on by itself, continuing the
          same agent session.
        </p>
      )}

      {!embedded && (
      <nav className="tabs">
        <button className={tab === 'activity' ? 'on' : ''} onClick={() => setTab('activity')}>
          Activity
        </button>
        <button className={tab === 'files' ? 'on' : ''} onClick={() => setTab('files')}>
          Files{view.assets.length ? ` (${view.assets.length})` : ''}
        </button>
        <button className={tab === 'subtasks' ? 'on' : ''} onClick={() => setTab('subtasks')}>
          Subtasks{started ? ` (${started})` : ''}
        </button>
        <button className={tab === 'lineage' ? 'on' : ''} onClick={() => setTab('lineage')}>
          Lineage{lineageGraph ? ` (${lineageGraph.edges.length})` : ''}
        </button>
      </nav>
      )}

      <div className={`panel-body${tab === 'activity' && scrollable ? ' with-jumps' : ''}`} ref={body} onScroll={tab === 'activity' ? onScroll : undefined}>
        {tab === 'subtasks' ? (
          <div className="subtask-family">
            {subtree && (
              <div className="subtree-controls">
                <button
                  disabled={subtreeBusy || !subtree.canPause}
                  title={subtree.canPause
                    ? `Pause the ${subtree.active} running or queued task${subtree.active === 1 ? '' : 's'} in this task and its subtasks`
                    : 'Nothing here or under it is running'}
                  onClick={() => void onSubtree('pause')}
                >
                  Pause{subtree.canPause && subtree.tasks > 1 ? ` all (${subtree.active})` : ''}
                </button>
                <button
                  disabled={subtreeBusy || !subtree.canResume}
                  title={subtree.canResume
                    ? `Resume the ${subtree.paused} paused task${subtree.paused === 1 ? '' : 's'} in this task and its subtasks`
                    : 'Nothing here or under it is paused'}
                  onClick={() => void onSubtree('resume')}
                >
                  Resume{subtree.canResume && subtree.tasks > 1 ? ` all (${subtree.paused})` : ''}
                </button>
                <span className="muted small">This task and everything it started, at any depth.</span>
              </div>
            )}
            {subtasksError && <p className="error-note">{subtasksError}</p>}
            {family === null && !subtasksError && <p className="muted small">Loading…</p>}
            {family && family.nodes.length <= 1 && (
              <p className="muted small">This task has no other attempts, and it was not started by a task and started none.</p>
            )}
            {family && family.nodes.length > 1 && (
              <>
                <p className="muted small">
                  Every task joined to this one: what started it, what it started, at any depth, and each
                  attempt with an arrow from the one before. This task is outlined; click another to open it.
                </p>
                <FamilyGraph graph={family} activeTaskId={taskId} onOpen={(id) => onOpenSubtask?.(id)} />
              </>
            )}
          </div>
        ) : tab === 'lineage' ? (
          <div className="subtask-family">
            <div className="tab-tools"><LineageToggle /></div>
            {lineageError && <p className="error-note">{lineageError}</p>}
            {lineageGraph === null && !lineageError && <p className="muted small">Loading…</p>}
            {lineageGraph && lineageGraph.nodes.length <= 1 && (
              <p className="muted small">
                No lineage yet — a task adds one when it finds the idea it works on was
                explored before (add_lineage), and the backfill links the history.
              </p>
            )}
            {lineageGraph && lineageGraph.nodes.length > 1 && !showLineage && (
              <p className="muted small">The lineage arrows are hidden — turn them on above to see the graph.</p>
            )}
            {lineageGraph && lineageGraph.nodes.length > 1 && showLineage && (
              <>
                <p className="muted small">
                  The tasks that explored the same idea as this one, in either direction: dotted
                  arrows, labelled with the idea and who contributed it. Not dependencies —
                  nobody waits on them. This task is outlined; click another to open it.
                </p>
                <FamilyGraph
                  graph={lineageGraph}
                  activeTaskId={taskId}
                  onOpen={(id) => (onOpenLineage ?? onOpenSubtask)?.(id)}
                />
              </>
            )}
          </div>
        ) : tab === 'files' ? (
          <>
            {/* What went in, before what came out. A task planned from a
                survey covers one part of the operator's own material, and
                until this was here the only record of which part was a
                sentence buried in the brief. */}
            {task.anchor && (
              <TaskInput
                anchor={task.anchor}
                project={task.project}
                onOpen={onOpen}
              />
            )}
            <AssetExplorer
              // The directory it writes into, relative to the assets root: the
              // project, then the output slug — which is the parent's for a
              // resumed or re-run attempt, not this task's own slug. Without the
              // project the lookup 404s for every task outside the default one.
              // Ideation and its proposals are in `ideas/`, not in the assets.
              slug={task.filesPath ?? (task.project ? `${task.project}/${task.outputSlug}` : task.outputSlug)}
              assets={view.assets}
              openPath={openPath}
              onOpen={(path) => onOpen({ kind: 'asset', path })}
            />
          </>
        ) : (
          <div className="feed" ref={feedBox}>
            {task.specPath && (
              <TaskSpec path={task.specPath} spawnedBy={task.spawnedBy} onOpenTask={onStarted} />
            )}
            {/* What the task was given. A follow-up shows the message that
                started it instead (echoed as its first notes), and a todo its spec. */}
            {!task.specPath && task.problem && !view.feed.some((i) => i.kind === 'note' && i.id.startsWith(`${task.id}-note-`)) && (
              <TaskBrief text={task.problem} />
            )}
            {view.feed.length === 0 && (
              <p className="muted small">
                {task.approval === 'pending'
                  ? <PendingNote linear={typeof task.options?.linear === 'string' ? task.options.linear : null} />
                  : task.state === 'paused'
                  ? 'Stopped before it finished. It goes again on its own when there is room.'
                  : 'Waiting for the agent to start…'}
              </p>
            )}
            {view.feed.map((item) => (
              <FeedRow key={item.id} item={item} taskId={task.id} onOpen={onOpen} onFile={openFile} />
            ))}
            {task.error && <ErrorNote text={firstLine(task.error)} detail={task.error} />}

            {/* The same "still working" marker the thread shows, at the end of
                the activity so it sits under the newest entry. */}
            {WORKING_STATES.has(task.state) && (
              <div className="chat-status">
                <span className="pulse" />
                {task.state === 'awaiting_input'
                  ? 'waiting for your answer…'
                  : task.activity || `${task.state}…`}
              </div>
            )}

            {view.queued.length > 0 && (
              <div className="queued-notes">
                <div className="card-kind">
                  Queued · {live ? 'sent when this task runs' : 'sending…'}
                </div>
                {view.queued.map((m) => (
                  <div key={m.id} className="queued-note">{m.body}</div>
                ))}
              </div>
            )}
          </div>
        )}
      </div>

      {/* To the start or the end of a long activity, centred over the note box. */}
      {tab === 'activity' && scrollable && (
        <div className="scroll-jumps">
          <button type="button" onClick={() => jump(false)} title="Scroll to the top" aria-label="Scroll to the top">⤒</button>
          <button type="button" onClick={() => jump(true)} title="Scroll to the bottom" aria-label="Scroll to the bottom">⤓</button>
        </div>
      )}

      {tab === 'activity' && (
        <TaskComposer
          taskId={task.id}
          live={live}
          // The task's own project, not whichever one the sidebar is showing:
          // a panel stays open while the picker moves.
          project={task.project ?? undefined}
          onQueued={(messages) => onQueued(task.id, messages)}
          onRouted={onRouted}
        />
      )}
      {confirmStop && (
        <div className="modal-scrim" onClick={() => setConfirmStop(false)}>
          <div
            className="modal"
            role="dialog"
            aria-modal="true"
            aria-labelledby="confirm-stop-title"
            onClick={(e) => e.stopPropagation()}
            onKeyDown={(e) => { if (e.key === 'Escape') setConfirmStop(false) }}
          >
            <h2 id="confirm-stop-title">Stop this task?</h2>
            <p className="muted small">
              <strong>{task.title}</strong> stops now, in the middle of whatever it is
              doing. What it has written so far stays, and Resume can pick it up again later.
            </p>
            <div className="modal-actions">
              <button className="ghost-btn" autoFocus onClick={() => setConfirmStop(false)}>
                Cancel
              </button>
              <button
                className="ghost-btn stop-btn"
                onClick={() => {
                  setConfirmStop(false)
                  void cancelTask(task.id)
                }}
              >
                Stop task
              </button>
            </div>
          </div>
        </div>
      )}
    </section>
  )
}

/**
 * Chat inside a task. What you type goes to the run straight away, stopping its
 * turn; a task with no run yet gets it when one starts, and a finished one starts
 * its next attempt. dex may decide it is other work and take it elsewhere
 * (design/26).
 */
function TaskComposer({
  taskId,
  live,
  project,
  onQueued,
  onRouted,
}: {
  onRouted?: (routed: Routed) => void
  taskId: string
  live: boolean
  /** Whose `datasets/` directory an attachment goes into. */
  project?: string
  onQueued: (messages: TaskMessage[]) => void
}) {
  const [draft, setDraft] = useState('')
  const [attached, setAttached] = useState<Attached[]>([])
  const [busy, setBusy] = useState(false)

  const submit = () => {
    const text = draft.trim()
    if (!text || busy) return
    setBusy(true)
    setDraft('')
    const sending = attached
    setAttached([])
    sendTaskMessage(taskId, text, namesOf(sending))
      .then(({ routed }) => (routed ? onRouted?.(routed) : getTaskMessages(taskId).then(onQueued)))
      .catch(() => {
        // Put the message back as it was, attachments included: the files are
        // already on the server, so retrying costs nothing but the click.
        setDraft(text)
        setAttached(sending)
      })
      .finally(() => setBusy(false))
  }

  return (
    <form
      className="task-composer"
      onSubmit={(e) => {
        e.preventDefault()
        submit()
      }}
    >
      <Attachments
        attached={attached}
        onChange={setAttached}
        project={project}
        disabled={busy}
      />
      <textarea
        rows={1}
        value={draft}
        enterKeyHint="send"
        placeholder={live ? 'Message this task…' : 'Ask for a change…'}
        onChange={(e) => setDraft(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
            e.preventDefault()
            submit()
          }
        }}
      />
      <button type="submit" className="send-btn" disabled={!draft.trim() || busy}>
        Send
      </button>
    </form>
  )
}

/** The address a summary's file link opens in a new tab: this task, on Files, with the file open. */
const fileHref = (path: string) => hrefWith({ tab: 'files', file: path, package: null, source: null })

/** A step's call as it was made: the command, or its input as name: value lines. */
function rawCall(item: { name: string; title: string; input?: Record<string, unknown> }): string {
  const input = item.input ?? {}
  const command = input.command ?? input.cmd ?? input.CommandLine
  if (command) return String(command)
  const keys = Object.keys(input)
  return keys.length ? keys.map((k) => `${k}: ${String(input[k])}`).join('\n') : item.name
}

function FeedRow({
  item,
  taskId,
  onOpen,
  onFile,
}: {
  item: FeedItem
  taskId: string
  onOpen: (target: ViewerTarget) => void
  /** Opens a file of the task's in its Files tab (a path from the assets root). */
  onFile?: (path: string) => void
}) {
  switch (item.kind) {
    case 'text':
      return (
        <div className={`feed-text ${item.streaming ? 'streaming' : ''}`}>
          <Prose text={item.text} />
        </div>
      )

    case 'thinking':
      // Collapsed by default; the summary shows enough to decide whether to open it.
      return (
        <details className="feed-thinking">
          <summary>
            Thinking
            <span className="thinking-peek">{item.text.slice(-70).replace(/\s+/g, ' ')}</span>
          </summary>
          <Prose text={item.text} />
        </details>
      )

    case 'tool':
      // The server says the step in words (dex/steps.py); a click opens the call exactly as it was made.
      return (
        <div className={`feed-tool ${item.status}`}>
          <details>
            <summary title={item.title}>
              <span className="tool-dot" />
              <span className="tool-title">{item.title}</span>
            </summary>
            <pre className="tool-raw">{rawCall(item)}</pre>
          </details>
          {item.status === 'error' && item.output && (
            <pre className="tool-out">{item.output.slice(0, 800)}</pre>
          )}
        </div>
      )

    case 'diff':
      // A diff indicator, not the diff itself — tapping opens it in the viewer.
      return (
        <button
          className="feed-diff"
          onClick={() => onOpen({ kind: 'diff', path: item.path, patch: item.patch })}
        >
          <span className="diff-icon">±</span>
          <span className="diff-path">{item.path}</span>
          <span className="counts">
            <span className="add">+{item.additions}</span> <span className="del">−{item.deletions}</span>
          </span>
        </button>
      )

    case 'question':
      return <QuestionRow item={item} taskId={taskId} />

    case 'approval':
      return (
        <div className={`feed-card approval ${item.decision ?? 'pending'}`}>
          <div className="card-kind">
            {item.auto ? 'Auto-approved' : item.decision ? 'Reviewed' : 'Needs approval'}
          </div>
          <div className="card-title">{item.title}</div>
          {item.decision ? (
            <div className="muted small">
              {item.auto
                ? 'Allowed automatically (auto-approve is on)'
                : item.decision === 'allow' ? 'Allowed' : 'Denied'}
            </div>
          ) : (
            <div className="actions">
              <button className="primary" onClick={() => void resolveApproval(taskId, item.id, 'allow')}>
                Allow
              </button>
              <button className="danger" onClick={() => void resolveApproval(taskId, item.id, 'deny')}>
                Deny
              </button>
            </div>
          )}
        </div>
      )

    case 'result':
      return (
        <div className="feed-result">
          {item.ok ? 'Finished' : 'Ended with an error'} · {item.turns} turns
          {item.costUsd ? ` · $${item.costUsd.toFixed(4)}` : ''}
          {item.summary && <Prose text={item.summary} links={item.links} onPath={onFile} hrefOf={fileHref} />}
        </div>
      )

    case 'note':
      return (
        <div className="feed-note">
          <div className="bubble user">{item.body}</div>
          <span className="muted small">{item.delivered ? 'sent' : 'queued'}</span>
        </div>
      )

    case 'error':
      return <ErrorNote text={firstLine(item.message)} detail={item.message} />
  }
}

function QuestionRow({
  item,
  taskId,
}: {
  item: Extract<FeedItem, { kind: 'question' }>
  taskId: string
}) {
  const [draft, setDraft] = useState('')
  if (item.answer !== undefined) {
    const fromEarlier = item.auto && item.reuse
    const why = fromEarlier
      ? 'Answered from your choice on this same question earlier'
      : item.auto
        ? 'Utility sharing is on, so dex said: '
        : 'You said: '
    return (
      <div className="feed-card question answered">
        {/* Said by whom matters: an automatic answer is dex acting on a
            standing setting or a choice the operator made recently, not a
            decision the operator made just now. */}
        <div className="card-kind">
          {fromEarlier ? 'Asked — answered from your earlier answer' : item.auto ? 'Asked — answered automatically' : 'Asked'}
        </div>
        <div className="card-title">
          <Prose text={item.question} />
        </div>
        <div className="muted small">
          {why}
          <Prose text={item.answer} inline />
        </div>
      </div>
    )
  }

  const send = (answer: string) => {
    if (answer.trim()) void answerQuestion(taskId, item.id, answer.trim())
  }

  return (
    <div className="feed-card question">
      <div className="card-kind">dex is asking</div>
      <div className="card-title">
        <Prose text={item.question} />
      </div>
      <div className="options">
        {item.options.map((option) => (
          // The label is rendered; `option` itself is what goes back, so the
          // agent receives the string it offered rather than stripped markup.
          <button key={option} className="option" onClick={() => send(option)}>
            <Prose text={option} inline />
          </button>
        ))}
      </div>
      <div className="freeform">
        <input
          value={draft}
          placeholder="or type an answer"
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => e.key === 'Enter' && send(draft)}
        />
        <button disabled={!draft.trim()} onClick={() => send(draft)}>Reply</button>
      </div>
    </div>
  )
}


/** The headline of a failure: its first line, which names what went wrong. */
function firstLine(message: string): string {
  const line = message.trim().split('\n')[0]
  return line.length > 200 ? `${line.slice(0, 200)}…` : line
}


/**
 * What a todo was asked to do, and by whom: above its activity, because a todo
 * has none until it runs, and approving one means reading this first.
 */
function TaskSpec({
  path,
  spawnedBy,
  onOpenTask,
}: {
  path: string
  spawnedBy?: string | null
  onOpenTask: (task: Task) => void
}) {
  const [spec, setSpec] = useState<string | null>(null)
  const [missing, setMissing] = useState(false)
  const [origin, setOrigin] = useState<Task | null>(null)

  useEffect(() => {
    let live = true
    setSpec(null)
    setMissing(false)
    readAsset(path)
      .then((asset) => {
        if (live && asset.kind === 'file') setSpec(asset.content)
      })
      .catch(() => live && setMissing(true))
    return () => { live = false }
  }, [path])

  useEffect(() => {
    let live = true
    setOrigin(null)
    if (spawnedBy) getTask(spawnedBy).then((task) => live && setOrigin(task)).catch(() => {})
    return () => { live = false }
  }, [spawnedBy])

  return (
    <div className="task-spec">
      <div className="card-kind">Spec</div>
      {origin && (
        <button className="task-origin" onClick={() => onOpenTask(origin)}>
          Proposed by <span>{origin.title}</span>
        </button>
      )}
      {spec !== null ? (
        <Suspense fallback={<p className="muted small">Loading the spec…</p>}>
          <Markdown source={spec} />
        </Suspense>
      ) : missing ? (
        <ErrorNote text="This todo has no SPEC.md." detail={`Not found: ${path}`} />
      ) : (
        <p className="muted small">Loading the spec…</p>
      )}
    </div>
  )
}

/** Briefs longer than this open folded, with a "Show all". */
const BRIEF_FOLD_CHARS = 700

/**
 * The input that started this task: its brief, as the agent received it, at the
 * top of the activity. Long ones (a plan's brief can run to pages) open folded.
 */
function TaskBrief({ text }: { text: string }) {
  const long = text.length > BRIEF_FOLD_CHARS || text.split('\n').length > 14
  const [open, setOpen] = useState(false)
  return (
    <div className={`task-spec task-brief${long && !open ? ' folded' : ''}`}>
      <div className="card-kind">Brief</div>
      <div className="task-brief-body">
        <Suspense fallback={<p className="muted small">{text.slice(0, BRIEF_FOLD_CHARS)}</p>}>
          <Markdown source={text} />
        </Suspense>
      </div>
      {long && (
        <button className="ghost-btn small task-brief-toggle" onClick={() => setOpen(!open)}>
          {open ? 'Show less' : 'Show all'}
        </button>
      )}
    </div>
  )
}

/**
 * The material this task was cut out of, above the files it produced.
 *
 * A URL is a link rather than a pane: dex serves the operator's own uploads
 * and will not proxy somebody else's site to put it in a frame, so the honest
 * thing is to hand the address to the browser. An uploaded document opens in
 * the preview pane at the anchored page, which is the whole reason the survey
 * records a page at all.
 */
function TaskInput({
  anchor,
  project,
  onOpen,
}: {
  anchor: SourceAnchor
  project: string | null
  onOpen: (target: ViewerTarget) => void
}) {
  const external = Boolean(anchor.url) && !anchor.page && !anchor.line
  return (
    <div className="task-input">
      <div className="card-kind">From your sources</div>
      {external ? (
        <a className="input-row" href={anchor.url} target="_blank" rel="noreferrer">
          <span className="input-icon" aria-hidden="true">🔗</span>
          <span className="input-name">{anchor.label || anchor.url}</span>
          <span className="input-where">opens in a new tab</span>
        </a>
      ) : (
        <button
          className="input-row"
          onClick={() =>
            onOpen({
              kind: 'source',
              project: project ?? '',
              name: anchor.source,
              anchor,
            })
          }
        >
          <span className="input-icon" aria-hidden="true">📄</span>
          <span className="input-name">{anchor.source}</span>
          <span className="input-where">{anchor.label}</span>
        </button>
      )}
      {/* The line between what was given and what was made. */}
      <div className="files-divider"><span>Produced by this task</span></div>
    </div>
  )
}

/** What a pending idea waits for. A mirrored one (design/32) can also be
 * approved by moving its Linear issue to Todo; this names the issue. */
function PendingNote({ linear }: { linear: string | null }) {
  const issue = linear?.match(/\/issue\/([A-Z]+-\d+)/)?.[1]
  if (!linear || !issue) return <>Waiting for your approval. Nothing runs until you approve it.</>
  return (
    <>
      Waiting for your approval: approve it here, or move{' '}
      <a href={linear} target="_blank" rel="noopener noreferrer">{issue}</a> to Todo in Linear. Nothing runs
      until then.
    </>
  )
}

