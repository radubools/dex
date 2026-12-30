import { useSyncExternalStore } from 'react'

/**
 * Whether the dotted lineage arrows are drawn, kept in the browser: the
 * toggle is the reader's, on every view that draws lineage — the task graph
 * (where it hides the links and the partners they reach in), the Lineage
 * view, and the task panel's Lineage tab.
 */
const KEY = 'dex.lineage'
const subs = new Set<() => void>()
let shown = typeof localStorage === 'undefined' || localStorage.getItem(KEY) !== '0'

function subscribe(fn: () => void) {
  subs.add(fn)
  return () => { subs.delete(fn) }
}

function snapshot() {
  return shown
}

export function useLineageShown(): boolean {
  return useSyncExternalStore(subscribe, snapshot)
}

export function setLineageShown(on: boolean) {
  shown = on
  try {
    localStorage.setItem(KEY, on ? '1' : '0')
  } catch {
    /* a private window keeps the choice for the session only */
  }
  for (const fn of subs) fn()
}

/** The toggle: a real checkbox, so its state is never in doubt — the dotted
 *  swatch shows what it draws, and the pill's border and text brighten while
 *  the arrows are on. The whole pill is the label: the word and the swatch
 *  toggle it too. */
export function LineageToggle() {
  const on = useLineageShown()
  return (
    <label className={`lineage-check${on ? ' on' : ''}`}
           title={on ? 'Hide the dotted lineage arrows' : 'Show the dotted lineage arrows'}>
      <input type="checkbox" checked={on} onChange={(e) => setLineageShown(e.target.checked)} />
      <span className="swatch" aria-hidden="true" />
      lineage
    </label>
  )
}
