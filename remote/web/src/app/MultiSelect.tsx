import { useEffect, useRef, useState } from 'react'

/**
 * A multi-select dropdown: a button naming the choice (or "None" / "N
 * selected"), opening a panel of checkboxes with All / None shortcuts. The
 * shape the project lists wanted — one control in the row, not a row of
 * checkboxes across the page. Closes on a click away or Escape, like the
 * page's other dropdowns.
 */
export function MultiSelect({ label, options, chosen, onChange, empty = 'None' }: {
  label: string
  options: { value: string; text?: string }[]
  chosen: string[]
  onChange: (next: string[]) => void
  /** What the button says with nothing chosen. */
  empty?: string
}) {
  const [open, setOpen] = useState(false)
  const box = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (!open) return
    const away = (e: PointerEvent) => {
      if (box.current && !box.current.contains(e.target as Node)) setOpen(false)
    }
    const key = (e: KeyboardEvent) => e.key === 'Escape' && setOpen(false)
    document.addEventListener('pointerdown', away)
    document.addEventListener('keydown', key)
    return () => {
      document.removeEventListener('pointerdown', away)
      document.removeEventListener('keydown', key)
    }
  }, [open])

  const one = options.find((o) => o.value === chosen[0])
  const shown = chosen.length === 0 ? empty
    : chosen.length === 1 ? (one?.text ?? one?.value ?? chosen[0])
    : `${chosen.length} selected`

  return (
    <div className="multi-select" ref={box}>
      <button type="button" className="ghost small" aria-expanded={open} aria-haspopup="listbox"
              onClick={() => setOpen((v) => !v)}>
        {label}: {shown} ▾
      </button>
      {open && (
        <div className="multi-panel" role="listbox" aria-label={label}>
          <button className="ghost-btn small" onClick={() => onChange(options.map((o) => o.value))}>All</button>
          <button className="ghost-btn small" onClick={() => onChange([])}>None</button>
          {options.map((o) => (
            <label key={o.value}>
              <input type="checkbox" checked={chosen.includes(o.value)}
                     onChange={(e) => onChange(e.target.checked
                       ? [...chosen, o.value]
                       : chosen.filter((x) => x !== o.value))} />
              {o.text ?? o.value}
            </label>
          ))}
          {options.length === 0 && <p className="muted small">Nothing to choose.</p>}
        </div>
      )}
    </div>
  )
}
