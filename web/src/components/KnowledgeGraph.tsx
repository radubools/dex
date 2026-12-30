import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { KgGraph, TaskGraphNode } from '../types'
import { GroupBoard, createdOf, groups, layout, triggerOf, useRoom, useZoom, ZoomControls } from './FamilyGraph'

/**
 * A project's knowledge graph: the ontology skill's entities as boxes and
 * their relations as arrows, drawn on the task graph's own board. Two
 * controls narrow it: a time period — only the nodes and edges added in it —
 * and a multi-select of the usernames that added edges. Click a box to read
 * it beside the graph.
 *
 * Pure: the caller hands it the graph — the app fetches `/api/kg`, the
 * dex-remote page reads the copy the bridge mirrors — so both draw the same
 * graph, and neither import path drags the other's plumbing in.
 */

const DAY_S = 24 * 3600

/** The periods the control offers; `all` is the default and shows everything. */
const PERIODS = [
  { id: 'day', label: '24h', seconds: DAY_S },
  { id: 'week', label: '7d', seconds: 7 * DAY_S },
  { id: 'month', label: '30d', seconds: 30 * DAY_S },
  { id: 'all', label: 'all', seconds: 0 },
] as const

type PeriodId = (typeof PERIODS)[number]['id']

const PERIOD_NAMES: Record<Exclude<PeriodId, 'all'>, string> = {
  day: '24 hours', week: '7 days', month: '30 days',
}

const when = (s: number) =>
  new Date(s * 1000).toLocaleDateString(undefined, { month: 'short', day: 'numeric' })

/** The window `back` periods before the current one (0: the current one). */
const windowOf = (period: PeriodId, back: number) => {
  const span = PERIODS.find((p) => p.id === period)?.seconds ?? 0
  if (!span) return { since: null as number | null, until: null as number | null, label: 'Everything added so far' }
  const until = Math.floor(Date.now() / 1000) - back * span
  const label = back === 0 ? `Last ${PERIOD_NAMES[period as Exclude<PeriodId, 'all'>]}`
    : `${when(until - span)} – ${when(until)}`
  return { since: until - span, until, label }
}

/**
 * What the controls leave: nodes and edges added in the window (both by
 * their own `createdAt`), and — when usernames are chosen — only the edges
 * those usernames added. Entities are not filtered by author: the control is
 * about who drew the arrows.
 */
function narrowed(g: KgGraph, period: PeriodId, back: number, authors: string[]): KgGraph {
  const { since, until } = windowOf(period, back)
  let nodes = g.nodes
  let edges = g.edges
  if (since !== null && until !== null) {
    nodes = nodes.filter((n) => n.createdAt !== null && n.createdAt >= since && n.createdAt <= until)
    edges = edges.filter((e) => e.createdAt != null && e.createdAt >= since && e.createdAt <= until)
  }
  if (authors.length > 0) edges = edges.filter((e) => e.createdBy != null && authors.includes(e.createdBy))
  return { ...g, nodes, edges }
}

/**
 * One arrow per pair: dagre draws no parallel edges, so several relations
 * between the same two entities become one arrow labelled with each of them
 * (`ruled · founded`). The detail pane still lists them one by one.
 */
function oneArrowPerPair(g: KgGraph): KgGraph {
  const seen = new Map<string, { edge: KgGraph['edges'][number]; labels: string[] }>()
  for (const e of g.edges) {
    const key = `${e.from}→${e.to}`
    const hit = seen.get(key)
    if (hit) {
      if (e.relation && !hit.labels.includes(e.relation)) hit.labels.push(e.relation)
    } else {
      seen.set(key, { edge: e, labels: e.relation ? [e.relation] : [] })
    }
  }
  return { ...g, edges: [...seen.values()].map(({ edge, labels }) => ({ ...edge, relation: labels.join(' · ') || undefined })) }
}

/** Who added edges, and how many each — the author filter's options. */
function creators(g: KgGraph): [string, number][] {
  const counts = new Map<string, number>()
  for (const e of g.edges) if (e.createdBy) counts.set(e.createdBy, (counts.get(e.createdBy) ?? 0) + 1)
  return [...counts.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
}

/** ‹ the period before · which period this is · the period after ›, over the period picker. */
function PeriodControl({ period, back, onPeriod, onBack }: {
  period: PeriodId
  back: number
  onPeriod: (period: PeriodId) => void
  onBack: (back: number) => void
}) {
  const { label } = windowOf(period, back)
  return (
    <div className="graph-period" role="group" aria-label="When the nodes and edges were added">
      <div className="segmented">
        {PERIODS.map((p) => (
          <button key={p.id} type="button" className={period === p.id ? 'on' : ''}
                  onClick={() => onPeriod(p.id)}>{p.label}</button>
        ))}
      </div>
      {period !== 'all' && (
        <div className="graph-days">
          <button className="ghost-btn small" onClick={() => onBack(back + 1)}
                  title="The period before" aria-label="The period before">‹</button>
          <span className="graph-day">{label}</span>
          <button className="ghost-btn small" disabled={back === 0} onClick={() => onBack(back - 1)}
                  title="The period after" aria-label="The period after">›</button>
          {back > 0 && (
            <button className="ghost-btn small" onClick={() => onBack(0)}
                    title="Back to the current period">Now</button>
          )}
        </div>
      )}
    </div>
  )
}

/** Which usernames' edges the graph shows, any number of them; none chosen is all. */
function AuthorFilter({ graph, chosen, onChange }: {
  graph: KgGraph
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

  const counts = new Map(creators(graph))
  // What the graph has now, and what is ticked even if its last edge moved on.
  const all = [...new Set([...counts.keys(), ...chosen])].sort()
  const label = chosen.length === 0 ? 'All authors'
    : chosen.length === 1 ? chosen[0]
    : `${chosen.length} authors`

  return (
    <details className="cost-filter" ref={box}>
      <summary aria-label="Filter by who added the edges">{label}</summary>
      <div className="cost-filter-menu">
        {chosen.length > 0 && (
          <button className="ghost-btn" onClick={() => onChange([])}>All authors</button>
        )}
        {all.map((n) => (
          <label key={n}>
            <input
              type="checkbox"
              checked={chosen.includes(n)}
              onChange={(e) => onChange(e.target.checked ? [...chosen, n] : chosen.filter((x) => x !== n))}
            />
            {triggerOf(n) || n}
            <span className="tag-count">{counts.get(n) ?? 0}</span>
          </label>
        ))}
        {all.length === 0 && <p className="muted small">No edges yet.</p>}
      </div>
    </details>
  )
}

/** What one entity is, beside the graph: its fields, and its relations one by one. */
function NodeDetail({ node, graph, onClose }: {
  node: TaskGraphNode
  graph: KgGraph
  onClose: () => void
}) {
  const byId = new Map(graph.nodes.map((n) => [n.id, n]))
  const relations = graph.edges.filter((e) => e.from === node.id || e.to === node.id)
  return (
    <aside className="kg-detail" aria-label={`About ${node.title}`}>
      <div className="kg-detail-head">
        <b>{node.title}</b>
        <button className="ghost-btn small" onClick={onClose} aria-label="Close" title="Close">✕</button>
      </div>
      <small className="kv"><span className="k">type</span><span className="v">{node.entityType ?? ''}</span></small>
      {node.aliases && node.aliases.length > 0 && (
        <small className="kv"><span className="k">aka</span><span className="v">{node.aliases.join(', ')}</span></small>
      )}
      {node.description ? <p className="small kg-desc">{node.description}</p> : null}
      <small className="kv"><span className="k">added</span><span className="v">{triggerOf(node.createdBy) || '—'} · {createdOf(node.createdAt)}</span></small>
      {node.updatedBy && (
        <small className="kv"><span className="k">changed</span><span className="v">{triggerOf(node.updatedBy)} · {createdOf(node.updatedAt)}</span></small>
      )}
      <p className="muted small kg-relations-title">Relations</p>
      <ul className="kg-relations">
        {relations.map((e) => {
          const out = e.from === node.id
          const other = byId.get(out ? e.to : e.from)
          return (
            <li key={e.id ?? `${e.from}-${e.to}-${e.relation ?? ''}`}>
              {out ? `${node.title} —${e.relation ?? 'related to'}→` : `${node.title} ←${e.relation ?? 'related to'}—`}{' '}
              {other?.title ?? '?'}
              <span className="muted"> · {triggerOf(e.createdBy) || '—'}</span>
            </li>
          )
        })}
        {relations.length === 0 && <li className="muted">None yet.</li>}
      </ul>
    </aside>
  )
}

export function KnowledgeGraph({ project, load, refreshMs = 30_000 }: {
  project: string
  /** Where the graph comes from: `/api/kg` here, the mirrored copy on dex-remote. */
  load: (project: string) => Promise<KgGraph>
  /** How often to ask again; the graph changes when a task writes to it. */
  refreshMs?: number
}) {
  const [graph, setGraph] = useState<KgGraph | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [period, setPeriod] = useState<PeriodId>('all')
  const [back, setBack] = useState(0)
  const [authors, setAuthors] = useState<string[]>([])
  const [selected, setSelected] = useState<string | null>(null)
  const [host, room] = useRoom()
  // The caller's loader changes identity on every render; read it at fetch
  // time instead of redrawing for it (the task graph does the same with its
  // click handlers).
  const loader = useRef(load)
  loader.current = load

  useEffect(() => {
    let live = true
    const fetchGraph = () => {
      loader.current(project)
        .then((g) => live && (setGraph(g), setError(null)))
        .catch((e: Error) => live && setError(e.message))
    }
    setGraph(null)
    setSelected(null)
    fetchGraph()
    const timer = setInterval(fetchGraph, refreshMs)
    return () => { live = false; clearInterval(timer) }
  }, [project, refreshMs])

  const shown = useMemo(
    () => (graph ? oneArrowPerPair(narrowed(graph, period, back, authors)) : null),
    [graph, period, back, authors],
  )
  const boards = useMemo(
    () => (shown ? groups(shown).map((group) => layout(shown, group)) : []),
    [shown],
  )
  const zoom = useZoom(boards, room)

  const selectedNode = graph?.nodes.find((n) => n.id === selected) ?? null
  const open = useCallback((node: TaskGraphNode) => {
    setSelected((cur) => (cur === node.id ? null : node.id))
  }, [])

  return (
    <section className="task-graph kg-view" aria-label="Knowledge graph">
      <div className="task-graph-body">
        <ZoomControls zoom={zoom} />
        <div className="task-graph-filters">
          <PeriodControl period={period} back={back}
                         onPeriod={(p) => { setPeriod(p); setBack(0) }} onBack={setBack} />
          {graph && graph.edges.length > 0 && (
            <AuthorFilter graph={graph} chosen={authors} onChange={setAuthors} />
          )}
        </div>
        {graph && shown && (graph.nodes.length > 0 || graph.edges.length > 0) && (
          <p className="muted small">
            {shown.nodes.length} of {graph.nodes.length} entities, {shown.edges.length} of {graph.edges.length} relations.
            {' '}Click an entity to read it beside the graph.
          </p>
        )}
        {error && !graph && <p className="error-note">{error}</p>}
        {graph && !graph.nodes.length && !graph.edges.length && (
          <p className="muted">{graph.message || 'The knowledge graph is empty — it fills as tasks write to it.'}</p>
        )}
        {graph && (graph.nodes.length > 0 || graph.edges.length > 0) && shown && !shown.nodes.length && (
          <p className="muted">Nothing was added in this period by these authors.</p>
        )}
        {!graph && !error && <p className="muted">Loading…</p>}
        <div className="kg-main">
          <div ref={host} className="task-graph-canvas" hidden={!shown?.nodes.length}>
            {boards.map((board) => (
              <GroupBoard key={board.key} board={board} scale={zoom.scale}
                          activeTaskId={selected} onOpen={open} />
            ))}
          </div>
          {selectedNode && graph && (
            <NodeDetail node={selectedNode} graph={graph} onClose={() => setSelected(null)} />
          )}
        </div>
        {/* The description is guidance for an empty graph; with entities on
            the board it is noise, and a failed poll must not bury the board
            under an error note either (the error shows only while there is
            no graph to show). */}
        {graph && !graph.nodes.length && !graph.edges.length && (
          <p className="muted small kg-about">
            The project's knowledge graph: its constructs as boxes, their
            relations as arrows. The period control shows only what was added
            in the window it names — ‹ and › step it back or forward — and the
            author filter keeps only the edges the chosen usernames added.
            Every row says who added it: dex for its own runs, a person's name
            otherwise.
          </p>
        )}
      </div>
    </section>
  )
}
