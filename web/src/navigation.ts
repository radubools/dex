import type { ViewerTarget } from './components/Viewer'

/**
 * Navigation history: every pane the reader opens is a step the back button
 * walks through, in order, whether it is the browser's back or a ‹ in a pane.
 *
 * A *place* is everything that says what is on screen: the project, thread
 * and tab (also in the URL, so a link or a reload lands there), the task
 * panel, the viewer, and which full-screen pane (costs, guide, users, skills)
 * is over them. Each place a reader navigates to is pushed onto the
 * browser's history with the place in `history.state`; going back restores
 * the place before it. Changes the app makes by itself (picking a default
 * project or thread, following a task's follow-up) replace the current entry
 * instead, so back never stops on a place the reader did not choose.
 */

export type View = 'home' | 'chat' | 'feed' | 'library' | 'ideas' | 'graph' | 'lineage' | 'kg'
export type Overlay = 'costs' | 'guide' | 'users' | 'skills' | null
/** The task panel's tabs, last to first: Lineage is last. */
export type TaskTab = 'activity' | 'files' | 'subtasks' | 'lineage'

export interface Place {
  project: string | null
  thread: string | null
  view: View
  task: string | null
  /** Which of the task panel's tabs is showing (absent in older entries: Activity). */
  taskTab?: TaskTab
  viewing: ViewerTarget | null
  overlay: Overlay
}

/** What dex keeps in `history.state`: the place, and how many steps into the app it is (0: the first). */
export interface NavState {
  dex: 1
  place: Place
  depth: number
}

export const navState = (): NavState | null => {
  const s = window.history.state as NavState | null
  return s && s.dex === 1 && s.place ? s : null
}

export const samePlace = (a: Place | null | undefined, b: Place | null | undefined): boolean =>
  !!a && !!b && JSON.stringify(a) === JSON.stringify(b)

/**
 * The URL for a place: project, thread and view, the open task and its tab,
 * and the file the viewer shows (`file`, `package` or `source`). A link or a
 * reload lands on all of it (`placeFromUrl`); the history entry still keeps
 * the whole place (a diff, a package's title) for back and forward.
 */
export function urlFor(place: Place): string {
  const params = new URLSearchParams(window.location.search)
  const put = (key: string, value: string | null | undefined) => (value ? params.set(key, value) : params.delete(key))
  put('project', place.project)
  put('thread', place.view !== 'home' ? place.thread : null)
  put('view', place.view !== 'chat' && place.view !== 'home' ? place.view : null)
  put('task', place.task)
  put('tab', place.task ? place.taskTab ?? 'activity' : null)
  const v = place.viewing
  put('file', v?.kind === 'asset' ? v.path : null)
  put('package', v?.kind === 'package' ? v.path : null)
  put('source', v?.kind === 'source' ? v.name : null)
  // Slashes read as they are: `file=alpha/widget/notes.md`, not `alpha%2Fwidget…`.
  return `${window.location.pathname}?${params.toString().replace(/%2F/gi, '/')}${window.location.hash}`
}

/** The address of this place with `changes` made to its query: a link's href (null removes a key). */
export function hrefWith(changes: Record<string, string | null>): string {
  const params = new URLSearchParams(window.location.search)
  for (const [key, value] of Object.entries(changes)) {
    if (value === null) params.delete(key)
    else params.set(key, value)
  }
  return `${window.location.pathname}?${params.toString().replace(/%2F/gi, '/')}${window.location.hash}`
}

const TABS: TaskTab[] = ['activity', 'files', 'subtasks', 'lineage']

/** The task, its tab and what the viewer shows, as the URL gives them (a pasted link, a fresh tab). */
export function placeFromUrl(): { task: string | null; taskTab: TaskTab; viewing: ViewerTarget | null } {
  const params = new URLSearchParams(window.location.search)
  const tab = params.get('tab') as TaskTab | null
  const file = params.get('file')
  const pkg = params.get('package')
  const source = params.get('source')
  const project = params.get('project')
  const viewing: ViewerTarget | null = file
    ? { kind: 'asset', path: file }
    : pkg
      ? { kind: 'package', path: pkg, title: pkg.split('/').filter(Boolean).pop() ?? pkg }
      : source && project
        ? { kind: 'source', project, name: source }
        : null
  return { task: params.get('task'), taskTab: tab && TABS.includes(tab) ? tab : 'activity', viewing }
}

/**
 * Records `place` as the current entry: pushed as a new step when the reader
 * navigated (`push`), else replacing the entry they are on. Nothing happens
 * when the entry already holds this place (a back or forward just restored it).
 */
export function record(place: Place, push: boolean): void {
  const now = navState()
  if (samePlace(now?.place, place)) return
  if (push && now) {
    window.history.pushState({ dex: 1, place, depth: now.depth + 1 } satisfies NavState, '', urlFor(place))
  } else {
    window.history.replaceState({ dex: 1, place, depth: now?.depth ?? 0 } satisfies NavState, '', urlFor(place))
  }
}

/** Whether there is a step in dex to go back to (else a pane's ‹ closes it instead of leaving dex). */
export const canGoBack = (): boolean => (navState()?.depth ?? 0) > 0
