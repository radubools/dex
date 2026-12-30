import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import dagre from '@dagrejs/dagre'
import type { TaskGraph as Graph, TaskGraphNode } from '../types'

/**
 * Drawing tasks as boxes and arrows: the layout (dagre places the boxes; they
 * are plain HTML) and one group's board, shared by the project's TaskGraph and
 * a task's FamilyGraph (the task panel's Subtasks tab). Nothing here talks to a
 * server, so dex-remote's page (remote/web) draws its task graphs with it too.
 */

export const STATE_LABEL: Record<string, string> = {
  todo: 'todo', queued: 'queued', running: 'running', awaiting_input: 'waiting on you',
  paused: 'paused', blocked: 'waiting on tasks', succeeded: 'done',
  failed: 'failed', cancelled: 'cancelled',
}

/** When a task last moved: its latest attempt's start or end. */
const stamp = (n: TaskGraphNode) => Math.max(n.createdAt ?? 0, n.finishedAt ?? 0)

/** A diagram's tasks, as indexes into the graph's nodes. */
type Group = { nodes: number[]; edges: Graph['edges']; alone: boolean }

/**
 * The graph split into its connected groups, newest first (by when the task
 * that asked, the one at the bottom, last started: steady while what it
 * waits on moves), then the tasks with no dependencies as one group, newest first.
 */
export function groups(g: Graph): Group[] {
  const index = new Map(g.nodes.map((n, i) => [n.id, i]))
  const parent = g.nodes.map((_, i) => i)
  const root = (i: number): number => (parent[i] === i ? i : (parent[i] = root(parent[i])))
  const edges = g.edges.filter((e) => index.has(e.from) && index.has(e.to))
  for (const e of edges) parent[root(index.get(e.from)!)] = root(index.get(e.to)!)
  const linked = new Set(edges.flatMap((e) => [index.get(e.from)!, index.get(e.to)!]))
  const byRoot = new Map<number, number[]>()
  g.nodes.forEach((_, i) => { if (linked.has(i)) byRoot.set(root(i), [...(byRoot.get(root(i)) ?? []), i]) })
  const waiters = new Set(edges.map((e) => index.get(e.from)!))
  const newest = (ids: number[]) => Math.max(...ids.filter((i) => waiters.has(i)).map((i) => g.nodes[i].createdAt ?? 0))
  const out: Group[] = [...byRoot.values()]
    .sort((a, b) => newest(b) - newest(a))
    .map((ids) => ({ nodes: ids, edges: edges.filter((e) => ids.includes(index.get(e.from)!)), alone: false }))
  const alone = g.nodes.map((_, i) => i).filter((i) => !linked.has(i)).sort((a, b) => stamp(g.nodes[b]) - stamp(g.nodes[a]))
  if (alone.length) out.push({ nodes: alone, edges: [], alone: true })
  return out
}

/**
 * The tasks in the chosen states (none chosen: all of them), and each request
 * that started one. Arrows go with the tasks: groups() keeps only those between
 * nodes that are left.
 */
/** At most this many of a task's children share a column; the rest go in further columns. */
const GRID_ROWS = 10

const NODE_WIDTH = 250
const NODE_HEIGHT = 150
const ROW_GAP = 14
const COLUMN_GAP = 14
const MIN_SCALE = 0.6
const BLOCK_PADDING = 10
const LABEL_HEIGHT = 30
/** The label pill's width estimate, per its CSS: two lines of at most thirty characters. */
const labelWidth = (label: string) => Math.min(label.length, 30) * 6.5 + 16

type Point = { x: number; y: number }
type Frame = Point & { key: string; width: number; height: number }
type Arrow = { key: string; path: string; dashed: boolean; dotted?: boolean; label: string | null; at: Point }
/** A group laid out: where each node and arrow goes, in unscaled pixels. */
type Board = { key: string; alone: boolean; width: number; height: number; nodes: (TaskGraphNode & Point)[]; arrows: Arrow[]; frames: Frame[] }

/** A smooth line through dagre's bend points: each corner rounded through the middles around it. */
function curve(points: Point[]): string {
  let path = `M${points[0].x} ${points[0].y}`
  for (let k = 1; k < points.length - 1; k++) {
    const [p, next] = [points[k], points[k + 1]]
    path += ` Q${p.x} ${p.y} ${(p.x + next.x) / 2} ${(p.y + next.y) / 2}`
  }
  const end = points[points.length - 1]
  return `${path} L${end.x} ${end.y}`
}

/** What an arrow says: in a family, a start is "started" (the task graph reads it as the starter waiting). */
const labelOf = (kind: Graph['edges'][number]['kind'], family: boolean) =>
  kind === 'continued' ? 'asked for a change'
    : kind === 'planned' ? 'planned'
    : kind === 'attempt' ? 'next attempt'
    : family && kind === 'started' ? 'started'
    : 'waits on'

/** When a box was made, its last line: the day and the hour. Shared with
 * the knowledge graph, which draws the same kind of box. */
export const createdOf = (createdAt: number | null | undefined) => {
  if (!createdAt) return ''
  const d = new Date(createdAt * 1000)
  return `${d.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' })} · ${d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit', hour12: false })}`
}

/** Who set a task in motion, as the box says it: a person's name, or dex
 * and the machinery that ran it (ideation, a todo). */
export const triggerOf = (createdBy?: string | null) =>
  !createdBy ? '' : createdBy.startsWith('dex:') ? `dex · ${createdBy.slice(4)}` : createdBy

/** Token counts the way a box says them: 850, 175k, 1.0M. */
export const fmtTokens = (n: number) =>
  n >= 1_000_000 ? `${(n / 1_000_000).toFixed(1)}M` : n >= 1000 ? `${Math.round(n / 1000)}k` : String(n)

/** Spend the way a box says it. */
export const fmtCost = (n: number) => `$${n.toFixed(2)}`

export function layout(g: Graph, group: Group, family = false): Board {
  const at = (i: number) => g.nodes[i]
  const key = at(group.nodes[0]).id
  // Tasks on their own stack in one column, in the order given.
  if (group.alone) {
    const nodes = group.nodes.map((i, row) => ({ ...at(i), x: 0, y: row * (NODE_HEIGHT + ROW_GAP) }))
    return { key, alone: true, width: NODE_WIDTH, height: nodes[nodes.length - 1].y + NODE_HEIGHT, nodes, arrows: [], frames: [] }
  }
  // Left to right: an edge runs from the task that waits (left) to the ones it waits on (right).
  const d = new dagre.graphlib.Graph()
  d.setDefaultEdgeLabel(() => ({}))
  const index = new Map(g.nodes.map((n, i) => [n.id, i]))
  // Newest first, so dagre lays the latest asks out first (at the top of their column).
  const edges = [...group.edges].sort((a, b) => stamp(at(index.get(b.to)!)) - stamp(at(index.get(a.to)!)))
  // A task with more than GRID_ROWS children that wait on nothing else keeps them
  // in a block of columns of GRID_ROWS, newest first, placed here: to dagre the
  // block is one big node with one arrow. Grid links for it to honour took ten
  // times as long, and an arrow to each of forty boxes says nothing one doesn't.
  const waiters = new Map<string, string[]>()
  for (const e of edges) waiters.set(e.to, [...(waiters.get(e.to) ?? []), e.from])
  const waits = new Set(edges.map((e) => e.from))
  const blocks = new Map<string, string[]>()
  for (const from of waits) {
    const leaves = edges
      .filter((e) => e.from === from && waiters.get(e.to)?.length === 1 && !waits.has(e.to))
      .map((e) => e.to)
    if (leaves.length > GRID_ROWS) blocks.set(from, leaves)
  }
  const inBlock = new Set([...blocks.values()].flat())
  const cell = (columns: number, rows: number) => ({
    width: columns * (NODE_WIDTH + COLUMN_GAP) - COLUMN_GAP + 2 * BLOCK_PADDING,
    height: rows * (NODE_HEIGHT + ROW_GAP) - ROW_GAP + 2 * BLOCK_PADDING,
  })
  for (const i of group.nodes) if (!inBlock.has(at(i).id)) d.setNode(at(i).id, { width: NODE_WIDTH, height: NODE_HEIGHT })
  for (const [from, leaves] of blocks) {
    d.setNode(`block:${from}`, cell(Math.ceil(leaves.length / GRID_ROWS), GRID_ROWS))
    d.setEdge(from, `block:${from}`, {})
  }
  const free = edges.filter((e) => !inBlock.has(e.to))
  // The layout rule: the gap between two columns fits the widest label that
  // crosses it — the arrow text lives in that gap, and boxes close enough to
  // touch it bury it. The estimate is the pill's own: two lines of thirty
  // characters, per its CSS.
  const labelFor = (e: Graph['edges'][number]) =>
    e.kind === 'relation' ? (e.relation || 'related to')
      : e.kind === 'lineage'
        ? (e.note ? `${e.note} · ${e.origin || 'lineage'}` : `lineage${e.origin ? ` · ${e.origin}` : ''}`)
        : labelOf(e.kind, family)
  const ranksep = Math.max(44, ...free.map((e) => labelWidth(labelFor(e))))
  d.setGraph({ rankdir: 'LR', nodesep: ROW_GAP, ranksep, edgesep: 8, marginx: 2, marginy: 2 })
  for (const e of free) d.setEdge(e.from, e.to, { width: labelWidth(labelFor(e)), height: LABEL_HEIGHT, labelpos: 'c' })
  dagre.layout(d)
  const spots = new Map<string, Point>()
  const frames = [...blocks].map(([from, leaves]) => {
    const { x, y, width, height } = d.node(`block:${from}`)
    const [left, top] = [x - width / 2, y - height / 2]
    leaves.forEach((id, k) => spots.set(id, {
      x: left + BLOCK_PADDING + Math.floor(k / GRID_ROWS) * (NODE_WIDTH + COLUMN_GAP),
      y: top + BLOCK_PADDING + (k % GRID_ROWS) * (NODE_HEIGHT + ROW_GAP),
    }))
    return { key: from, x: left, y: top, width, height }
  })
  const nodes = group.nodes.map((i) => {
    const { id } = at(i)
    if (spots.has(id)) return { ...at(i), ...spots.get(id)! }
    const { x, y } = d.node(id)
    return { ...at(i), x: x - NODE_WIDTH / 2, y: y - NODE_HEIGHT / 2 }
  })
  const arrows: Arrow[] = free.map((e) => {
    const { points, x, y } = d.edge(e.from, e.to) as { points: Point[]; x: number; y: number }
    return {
      key: `${e.from}-${e.to}`,
      path: curve(points),
      dashed: e.kind === 'continued' || e.kind === 'attempt',
      dotted: e.kind === 'lineage',
      label: labelFor(e),
      at: { x, y },
    }
  })
  for (const from of blocks.keys()) {
    const { points } = d.edge(from, `block:${from}`) as { points: Point[] }
    arrows.push({ key: `${from}-block`, path: curve(points), dashed: false, label: null, at: points[0] })
  }
  const { width = 0, height = 0 } = d.graph()
  return { key, alone: false, width, height, nodes, arrows, frames }
}

/** A group's boxes and arrows. Memoized: the app re-renders on every streamed event. */
export const GroupBoard = memo(function GroupBoard({ board, scale, activeTaskId, onOpen }: {
  board: Board
  scale: number
  activeTaskId: string | null
  onOpen: (node: TaskGraphNode) => void
}) {
  const { width, height } = board
  // Labels the reader opened with a click; hover opens them without one.
  const [openLabels, setOpenLabels] = useState<Set<string>>(new Set())
  // A pinned label contracts when the reader clicks anywhere but a label.
  useEffect(() => {
    if (!openLabels.size) return
    const close = (e: Event) => {
      if ((e.target as HTMLElement | null)?.closest?.('.task-graph-label')) return
      setOpenLabels(new Set())
    }
    document.addEventListener('pointerdown', close)
    return () => document.removeEventListener('pointerdown', close)
  }, [openLabels.size])
  return (
    <div className={`task-graph-group${board.alone ? ' alone' : ''}`}>
      {board.alone && <p className="muted small">On their own</p>}
      <div style={{ width: width * scale, height: height * scale }}>
        <div className="task-graph-board" style={{ width, height, transform: `scale(${scale})` }}>
          <svg width={width} height={height} aria-hidden="true">
            <defs>
              <marker id="task-graph-head" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto">
                <path d="M0 0 L8 4 L0 8 z" />
              </marker>
            </defs>
            {board.arrows.map((a) => (
              <path key={a.key} d={a.path} markerEnd="url(#task-graph-head)"
                    strokeDasharray={a.dotted ? '2 3' : a.dashed ? '4 3' : undefined} />
            ))}
          </svg>
          {board.frames.map((f) => (
            <div key={f.key} className="task-graph-block" style={{ left: f.x, top: f.y, width: f.width, height: f.height }} />
          ))}
          {board.arrows.map((a) => a.label && (
            <span key={a.key}
                  className={`task-graph-label${openLabels.has(a.key) ? ' expanded' : ''}`}
                  style={{ left: a.at.x, top: a.at.y }}
                  onClick={() => setOpenLabels((s) => (s.has(a.key) ? new Set() : new Set([a.key])))}>
              {a.label}
            </span>
          ))}
          {board.nodes.map((n) => {
            const request = n.kind === 'request'
            const entity = n.kind === 'entity'
            const by = triggerOf(n.createdBy)
            const stateText = `${STATE_LABEL[n.state ?? ''] ?? n.state ?? ''}${n.attempt > 1 ? ` · attempt ${n.attempt}` : ''}`
            const made = createdOf(n.createdAt)
            return (
              <button
                key={n.id}
                className={`graph-node card ${n.state ?? ''}${request ? ' request' : ''}${entity ? ' entity' : ''}${n.id === activeTaskId ? ' open' : ''}`}
                style={{ left: n.x, top: n.y, width: NODE_WIDTH, height: NODE_HEIGHT }}
                title={n.title}
                onClick={() => onOpen(n)}
              >
                <b>{n.title}</b>
                {entity ? (
                  <>
                    <small className="kv"><span className="k">type</span><span className="v">{n.entityType ?? ''}</span></small>
                    {n.aliases && n.aliases.length > 0 && (
                      <small className="kv"><span className="k">aka</span><span className="v">{n.aliases.join(', ')}</span></small>
                    )}
                    {by && <small className="kv"><span className="k">by</span><span className="v">{by}</span></small>}
                    {made && <small className="kv"><span className="k">made</span><span className="v">{made}</span></small>}
                  </>
                ) : request ? (
                  <>
                    <small className="kv"><span className="k">kind</span><span className="v">request</span></small>
                    <small className="kv"><span className="k">done</span><span className="v">{n.done ?? 0} of {n.tasks ?? 0}</span></small>
                  </>
                ) : (
                  <>
                    <small className="kv"><span className="k">state</span><span className="v">{stateText}</span></small>
                    {by && <small className="kv"><span className="k">by</span><span className="v">{by}</span></small>}
                    <small className="kv"><span className="k">thread</span><span className="v">{n.threadTitle ?? 'none'}</span></small>
                    {made && <small className="kv"><span className="k">made</span><span className="v">{made}</span></small>}
                    {n.contextTokens ? <small className="kv"><span className="k">ctx</span><span className="v">{fmtTokens(n.contextTokens)}</span></small> : null}
                    {n.costUsd ? <small className="kv"><span className="k">cost</span><span className="v">{fmtCost(n.costUsd)}</span></small> : null}
                  </>
                )}
              </button>
            )
          })}
        </div>
      </div>
    </div>
  )
})

/** The width of a column, as it changes (a side pane opening or closing, a divider dragged). */
export function useRoom() {
  const host = useRef<HTMLDivElement>(null)
  const [room, setRoom] = useState(0)
  useLayoutEffect(() => {
    const el = host.current
    if (!el) return
    setRoom(el.clientWidth)
    if (typeof ResizeObserver === 'undefined') return
    const ro = new ResizeObserver(() => setRoom(el.clientWidth))
    ro.observe(el)
    return () => ro.disconnect()
  }, [])
  return [host, room] as const
}

/** One scale for every diagram: the one that fits the widest; past what can be read, the widest scrolls sideways. */
export const fit = (boards: { width: number }[], room: number) =>
  room > 4 ? Math.max(MIN_SCALE, Math.min(1, (room - 4) / Math.max(1, ...boards.map((b) => b.width)))) : 1

const ZOOM_STEP = 1.25
const ZOOM_MIN = 0.25
const ZOOM_MAX = 3

export type Zoom = {
  scale: number
  /** The reader has zoomed by hand; fit is offered again. */
  manual: boolean
  zoomIn: () => void
  zoomOut: () => void
  fitTo: () => void
}

/** The reader's own scale on top of the fit: each step multiplies from
 * wherever the graph is, and fit returns to the automatic scale. A manual
 * scale survives a resize; the automatic one follows the room, as always.
 * `initial` opens the graph at a fixed scale instead of the fit (the
 * knowledge graph opens at 100%); fit then means the fit again. */
export function useZoom(boards: { width: number }[], room: number, initial?: number): Zoom {
  const auto = fit(boards, room)
  const start = initial ?? auto
  const [manual, setManual] = useState<number | null>(null)
  const step = useCallback((dir: 1 | -1) => setManual((m) => {
    const base = m ?? start
    return Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, base * (dir > 0 ? ZOOM_STEP : 1 / ZOOM_STEP)))
  }), [start])
  return {
    scale: manual ?? start,
    manual: manual !== null || start !== auto,
    zoomIn: () => step(1),
    zoomOut: () => step(-1),
    fitTo: () => setManual(initial === undefined ? null : auto),
  }
}

/** Top-right of the graph: out, the scale it's at, in, and back to fit. */
export function ZoomControls({ zoom }: { zoom: Zoom }) {
  return (
    <div className="zoom-controls sticky">
      <button type="button" className="ghost-btn small" onClick={zoom.zoomOut} title="Zoom out" aria-label="Zoom out">−</button>
      <span className="zoom-pct" title="The graph's scale">{Math.round(zoom.scale * 100)}%</span>
      <button type="button" className="ghost-btn small" onClick={zoom.zoomIn} title="Zoom in" aria-label="Zoom in">+</button>
      <button type="button" className="ghost-btn small" onClick={zoom.fitTo} title="Fit to the pane" aria-label="Fit to the pane" disabled={!zoom.manual}>⤢</button>
    </div>
  )
}

/**
 * A task's family (the task panel's Subtasks tab): every task joined to it at
 * any depth, by what started what and by attempts, each attempt a box of its
 * own with an arrow from the one before. Drawn as the task graph draws a
 * group, with the open task outlined and scrolled into view; a click on
 * another box opens that task.
 */
export function FamilyGraph({ graph, activeTaskId, onOpen }: {
  graph: Graph
  activeTaskId: string
  onOpen: (id: string) => void
}) {
  const [host, room] = useRoom()
  const boards = useMemo(() => groups(graph).map((group) => layout(graph, group, true)), [graph])
  const zoom = useZoom(boards, room)
  const openRef = useRef(onOpen)
  openRef.current = onOpen
  const open = useCallback((node: TaskGraphNode) => {
    if (node.id !== activeTaskId) openRef.current(node.id)
  }, [activeTaskId])

  // The open task in view: its group scrolled sideways, the pane up or down.
  // Set directly, as the activity's scroller is (scrollIntoView would move the app shell too).
  useLayoutEffect(() => {
    const el = host.current?.querySelector<HTMLElement>('.graph-node.open')
    if (!el) return
    const box = el.getBoundingClientRect()
    const group = el.closest<HTMLElement>('.task-graph-group')
    if (group) {
      const g = group.getBoundingClientRect()
      group.scrollLeft += box.left - g.left - (group.clientWidth - box.width) / 2
    }
    // dex's task panel, or any other scroller that marks itself (dex-remote's page).
    const pane = el.closest<HTMLElement>('.panel-body, [data-graph-pane]')
    if (pane) {
      const p = pane.getBoundingClientRect()
      if (box.top < p.top || box.bottom > p.bottom) pane.scrollTop += box.top - p.top - (pane.clientHeight - box.height) / 2
    }
  }, [boards, zoom.scale, activeTaskId, host])

  return (
    <div ref={host} className="task-graph-canvas family-graph">
      <ZoomControls zoom={zoom} />
      {boards.map((board) => (
        <GroupBoard key={board.key} board={board} scale={zoom.scale} activeTaskId={activeTaskId} onOpen={open} />
      ))}
    </div>
  )
}

