import { useMemo, useState } from 'react'

/** A file's extension, lower case without the dot ('' when it has none). */
export function extensionOf(path: string): string {
  const name = path.split('/').pop() ?? path
  const dot = name.lastIndexOf('.')
  return dot > 0 ? name.slice(dot + 1).toLowerCase() : ''
}

/** The paths matching every keyword (anywhere in the path, case ignored) and,
 *  when one is chosen, the extension. */
export function filterFiles<T>(items: T[], pathOf: (item: T) => string, query: string, ext: string): T[] {
  const words = query.toLowerCase().split(/\s+/).filter(Boolean)
  return items.filter((item) => {
    const path = pathOf(item)
    if (ext !== ALL && extensionOf(path) !== ext) return false
    const hay = path.toLowerCase()
    return words.every((w) => hay.includes(w))
  })
}

const ALL = '*'

/** Below this many files a list is short enough to read, and shows no filter. */
const MIN_FILES = 2

/**
 * A search box and a file-type dropdown over a list of files, with the list
 * they leave. The dropdown offers the extensions present, with how many files
 * have each. `pathOf` gives what the keywords match: the name as shown.
 */
export function useFileFilter<T>(items: T[], pathOf: (item: T) => string) {
  const [query, setQuery] = useState('')
  const [ext, setExt] = useState(ALL)
  const counts = useMemo(() => {
    const out = new Map<string, number>()
    for (const item of items) {
      const e = extensionOf(pathOf(item))
      out.set(e, (out.get(e) ?? 0) + 1)
    }
    return [...out.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
  }, [items, pathOf])
  // A type that is no longer in the list (the task moved on) stops filtering.
  const chosen = ext === ALL || counts.some(([e]) => e === ext) ? ext : ALL
  const shown = useMemo(() => filterFiles(items, pathOf, query, chosen), [items, pathOf, query, chosen])
  const filtering = query.trim() !== '' || chosen !== ALL

  const bar = items.length < MIN_FILES ? null : (
    <div className="file-filter" role="search">
      <input
        type="search"
        className="file-filter-query"
        placeholder="Filter files by keywords"
        aria-label="Filter files by keywords"
        value={query}
        onChange={(e) => setQuery(e.target.value)}
        onKeyDown={(e) => { if (e.key === 'Escape' && query) { e.stopPropagation(); setQuery('') } }}
      />
      <select
        className="file-filter-ext"
        aria-label="File type"
        value={chosen}
        onChange={(e) => setExt(e.target.value)}
      >
        <option value={ALL}>All types ({items.length})</option>
        {counts.map(([e, n]) => (
          <option key={e} value={e}>{e ? `.${e}` : 'no extension'} ({n})</option>
        ))}
      </select>
      {filtering && (
        <span className="file-filter-count muted small">
          {shown.length} of {items.length}
          <button type="button" className="file-filter-clear" onClick={() => { setQuery(''); setExt(ALL) }}>Clear</button>
        </span>
      )}
    </div>
  )
  const empty = filtering && shown.length === 0
    ? <p className="muted small">No files match.</p>
    : null
  return { bar, shown, empty }
}
