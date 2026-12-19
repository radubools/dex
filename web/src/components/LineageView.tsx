import { useEffect, useMemo, useState } from 'react'
import { getLineage } from '../api'
import type { TaskGraph as Graph, TaskGraphNode } from '../types'
import { GroupBoard, groups, layout, useRoom, useZoom, ZoomControls } from './FamilyGraph'
import { LineageToggle, useLineageShown } from '../LineageToggle'

/**
 * The project's lineage in one view: the tasks a lineage link touches, and
 * the links between them — drawn the way the Task graph draws its groups,
 * with the arrows dotted, because lineage is not a wait: nobody blocks on
 * it. It says what the Task graph shows in pieces — the same idea, explored
 * by different tasks, by whom. Clicking a task opens it beside the graph.
 */
export function LineageView({ project, onOpenTask }: {
  project: string
  onOpenTask: (node: TaskGraphNode) => void
}) {
  const [graph, setGraph] = useState<Graph | null>(null)
  const [error, setError] = useState<string | null>(null)
  const showLineage = useLineageShown()
  const [host, room] = useRoom()

  useEffect(() => {
    let live = true
    setGraph(null)
    getLineage(project)
      .then((g) => live && (setGraph(g), setError(null)))
      .catch((e: Error) => live && setError(e.message))
    return () => { live = false }
  }, [project])

  const boards = useMemo(
    () => (graph && graph.nodes.length ? groups(graph).map((group) => layout(graph, group)) : []),
    [graph],
  )
  const zoom = useZoom(boards, room)

  return (
    <section className="task-graph" aria-label="Lineage">
      <div className="task-graph-body">
        <ZoomControls zoom={zoom} />
        <div className="task-graph-filters"><LineageToggle /></div>
        {graph && (
          <p className="muted small">
            {graph.nodes.length} task{graph.nodes.length === 1 ? '' : 's'}, {graph.edges.length} lineage link
            {graph.edges.length === 1 ? '' : 's'}. Dotted arrows are lineage — the same idea explored by
            different tasks, labelled with the idea and who contributed it. Not dependencies: nobody waits
            on them. Click a task to open it beside the graph.
          </p>
        )}
        {error && <p className="error-note">{error}</p>}
        {graph && !graph.nodes.length && !error && (
          <p className="muted">
            No lineage yet — tasks record it with add_lineage when they find the idea they work on was
            explored before, and the backfill links the history.
          </p>
        )}
        {graph && graph.nodes.length > 0 && !showLineage && (
          <p className="muted">The lineage arrows are hidden — turn them on above to see the graph.</p>
        )}
        <div ref={host} className="task-graph-canvas" hidden={!graph?.nodes.length || !showLineage}>
          {boards.map((board) => (
            <GroupBoard key={board.key} board={board} scale={zoom.scale} activeTaskId={null} onOpen={onOpenTask} />
          ))}
        </div>
      </div>
    </section>
  )
}