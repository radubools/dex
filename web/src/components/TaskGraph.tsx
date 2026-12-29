import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { getTaskGraph } from '../api'
import { LineageToggle, useLineageShown } from '../LineageToggle'
import type { TaskGraph as Graph, TaskGraphNode } from '../types'
import { GroupBoard, STATE_LABEL, groups, layout, useRoom, useZoom, ZoomControls } from './FamilyGraph'

// A task's family (the task panel's Subtasks tab) lives beside the layout it
// shares with this graph, in a module that needs no server.
export { FamilyGraph } from './FamilyGraph'

/**
 * A project's task graph (design/18_task_dependencies.md), one day at a time:
 * the tasks spawned in the last 24 hours to begin with, and ‹ › step back and
 * forward a day, each step fetching exactly the tasks created in that day,
 * whatever their state, with an arrow from each task to the ones it waits on. Each request
 * whose plan started tasks stands at the head of them, an arrow to each. Each group of
 * connected tasks is its own diagram, drawn left to right (the task that asked
 * on the left, what it asked for to its right, in columns of at most ten); the
 * groups stack newest first, and
 * tasks with no dependencies share one column at the end, newest at the top.
 * Refetched when the event stream reports a task change (and every half
 * minute in case it is down); a click opens a task. dagre places the boxes and
 * they are plain HTML, so a filter or an update lands within a frame or two.
 */

// The event stream drives refreshes (App's `changes`): a fetch this long after
// the last reported change, and a slow poll in case the stream is down.
const SETTLE_MS = 400
const FALLBACK_MS = 30_000
const DAY_S = 24 * 3600

/** The window `back` days before the last 24 hours (0: the last 24 hours), in epoch seconds. */
const windowOf = (back: number) => {
  const until = Math.floor(Date.now() / 1000) - back * DAY_S
  return { since: until - DAY_S, until }
}

const when = (s: number) =>
  new Date(s * 1000).toLocaleString(undefined, { weekday: 'short', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })

/** ‹ the day before · what day this is · the day after ›. */
function DayStepper({ back, onChange }: { back: number; onChange: (back: number) => void }) {
  const { since, until } = windowOf(back)
  return (
    <div className="graph-days" role="group" aria-label="Which day">
      <button className="ghost-btn small" onClick={() => onChange(back + 1)} title="The day before" aria-label="The day before">‹</button>
      <span className="graph-day" title={`${when(since)} – ${when(until)}`}>
        {back === 0 ? 'Last 24 hours' : back === 1 ? '24–48 hours ago' : `${when(since)} – ${when(until)}`}
      </span>
      <button className="ghost-btn small" disabled={back === 0} onClick={() => onChange(back - 1)} title="The day after" aria-label="The day after">›</button>
      {back > 1 && (
        <button className="ghost-btn small" onClick={() => onChange(0)} title="Back to the last 24 hours">Today</button>
      )}
    </div>
  )
}

/**
 * The tasks in the chosen states (none chosen: all of them), and each request
 * that started one. Arrows go with the tasks: groups() keeps only those between
 * nodes that are left.
 */
function narrowed(g: Graph, states: string[]): Graph {
  if (states.length === 0) return g
  const kept = new Set(g.nodes.filter((n) => n.kind !== 'request' && states.includes(n.state ?? '')).map((n) => n.id))
  const asked = new Set(g.edges.flatMap((e) => (kept.has(e.to) ? [e.from] : kept.has(e.from) ? [e.to] : [])))
  return { ...g, nodes: g.nodes.filter((n) => kept.has(n.id) || (n.kind === 'request' && asked.has(n.id))) }
}

/** Which task states the graph shows, any number of them; none chosen is all. */
function StatusFilter({ graph, chosen, onChange }: {
  graph: Graph
  chosen: string[]
  onChange: (next: string[]) => void
}) {
  const box = useRef<HTMLDetailsElement>(null)

  useEffect(() => {
    const away = (e: PointerEvent) => {
      if (box.current && !box.current.contains(e.target as Node)) box.current.open = false
    }
    document.addEventListener('pointerdown', away)
    return () => document.removeEventListener('pointerdown', away)
  }, [])

  const counts = new Map<string, number>()
  for (const n of graph.nodes) if (n.kind !== 'request' && n.state) counts.set(n.state, (counts.get(n.state) ?? 0) + 1)
  // What the graph has now, and what is ticked even if its last task just moved on.
  const states = Object.keys(STATE_LABEL).filter((s) => counts.has(s) || chosen.includes(s))
  const label = chosen.length === 0 ? 'All statuses'
    : chosen.length === 1 ? STATE_LABEL[chosen[0]]
    : `${chosen.length} statuses`

  return (
    <details className="cost-filter" ref={box}>
      <summary aria-label="Filter by status">{label}</summary>
      <div className="cost-filter-menu">
        {chosen.length > 0 && (
          <button className="ghost-btn" onClick={() => onChange([])}>All statuses</button>
        )}
        {states.map((s) => (
          <label key={s}>
            <input
              type="checkbox"
              checked={chosen.includes(s)}
              onChange={(e) => onChange(e.target.checked ? [...chosen, s] : chosen.filter((x) => x !== s))}
            />
            {STATE_LABEL[s]}
            <span className="tag-count">{counts.get(s) ?? 0}</span>
          </label>
        ))}
      </div>
    </details>
  )
}

export function TaskGraph({
  project,
  changes = 0,
  activeTaskId = null,
  onOpenTask,
  onOpenRequest,
}: {
  project: string
  /** Bumped by the app when the event stream reports a task change: refetch soon. */
  changes?: number
  /** The task open in the side panel: its node is outlined. */
  activeTaskId?: string | null
  onOpenTask: (node: TaskGraphNode) => void
  /** A request's node: its thread, where the plan and its tasks are. */
  onOpenRequest?: (node: TaskGraphNode) => void
}) {
  const [graph, setGraph] = useState<Graph | null>(null)
  const [error, setError] = useState<string | null>(null)
  /** How many days back from the last 24 hours (0: the last 24 hours). */
  const [back, setBack] = useState(0)
  const [states, setStates] = useState<string[]>([])
  const [host, room] = useRoom()
  // The parent's handler changes on every render of the app (which re-renders
  // on every streamed event); read it at click time instead of redrawing for it.
  const showLineage = useLineageShown()
  const openTask = useRef(onOpenTask)
  openTask.current = onOpenTask
  const openRequest = useRef(onOpenRequest)
  openRequest.current = onOpenRequest

  // Fetches: at once, soon after each change the stream reports (several
  // close together make one fetch), and every so often in case the stream dropped.
  const load = useRef<() => void>(() => {})
  useEffect(() => {
    let live = true
    // The window is worked out at each fetch, so the last 24 hours move with the clock.
    load.current = () => {
      getTaskGraph(project, windowOf(back), showLineage)
        .then((g) => live && (setGraph(g), setError(null)))
        .catch((e: Error) => live && setError(e.message))
    }
    setGraph(null)
    load.current()
    const timer = setInterval(() => load.current(), FALLBACK_MS)
    return () => { live = false; clearInterval(timer) }
  }, [project, back, showLineage])
  useEffect(() => {
    if (!changes) return
    const t = setTimeout(() => load.current(), SETTLE_MS)
    return () => clearTimeout(t)
  }, [changes])

  const shown = useMemo(() => graph && narrowed(graph, states), [graph, states])

  const boards = useMemo(
    () => (shown ? groups(shown).map((group) => layout(shown, group)) : []),
    [shown],
  )

  // Clicks by node kind, read at click time: the board keeps its memo.
  const open = useCallback((node: TaskGraphNode) => {
    if (node.kind === 'request') openRequest.current?.(node)
    else openTask.current(node)
  }, [])

  // One scale for every diagram (the one that fits the widest in the column),
  // so a small group is not blown up to the full width — and the reader's
  // own zoom on top of it.
  const zoom = useZoom(boards, room)

  const ids = new Set(shown?.nodes.map((n) => n.id))
  const requests = shown?.nodes.filter((n) => n.kind === 'request').length ?? 0
  const tasks = (shown?.nodes.length ?? 0) - requests
  const edges = shown?.edges.filter((e) => e.kind !== 'planned' && ids.has(e.from) && ids.has(e.to)).length ?? 0
  return (
    <section className="task-graph" aria-label="Task graph">
      <div className="task-graph-body">
        <ZoomControls zoom={zoom} />
        <div className="task-graph-filters">
          <DayStepper back={back} onChange={setBack} />
          {graph && graph.nodes.length > 0 && (
            <StatusFilter graph={graph} chosen={states} onChange={setStates} />
          )}
          <LineageToggle />
        </div>
        {graph && (
          <p className="muted small">
            {tasks} task{tasks === 1 ? '' : 's'}{requests ? ` from ${requests} request${requests === 1 ? '' : 's'}` : ''}, {edges} dependenc{edges === 1 ? 'y' : 'ies'}. Click a task to open it beside the graph, or a request to open its thread.
          </p>
        )}
        {error && <p className="error-note">{error}</p>}
        {graph && !graph.nodes.length && (
          <p className="muted">No tasks were started in this project in this day.</p>
        )}
        {graph && graph.nodes.length > 0 && !shown?.nodes.length && (
          <p className="muted">No tasks with this status.</p>
        )}
        {!graph && !error && <p className="muted">Loading…</p>}
        <div ref={host} className="task-graph-canvas" hidden={!shown?.nodes.length}>
          {boards.map((board) => (
            <GroupBoard key={board.key} board={board} scale={zoom.scale} activeTaskId={activeTaskId} onOpen={open} />
          ))}
        </div>
        <p className="muted small">
          The tasks started in the day shown, whatever became of them; ‹ and › step
          a day back or forward. Each group of connected tasks is drawn left to right, newest group first: a
          request (rounded) points to the tasks its plan started, and an arrow runs
          right from a task to the tasks it waits on. More than ten are one framed
          block, in columns of ten, with one arrow to it. A task
          waiting on others is
          blocked: it holds no slot, and resumes first once they are all done.
        </p>
      </div>
    </section>
  )
}
