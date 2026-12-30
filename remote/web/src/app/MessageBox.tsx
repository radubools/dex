import { useLayoutEffect, useRef, useState } from 'react'
import type React from 'react'
import { uploadAttachment, type Attachment } from './data'

/** A file picked in the composer: uploaded at once, sent by id. */
function size(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 ** 2) return `${(bytes / 1024).toFixed(0)} KB`
  return `${(bytes / 1024 ** 2).toFixed(1)} MB`
}

type Picked = { key: number; file: File; fraction: number; attachment?: Attachment; error?: string }

let pickedKeys = 0

/** A message with attachments: files upload to the bucket as soon as they
 *  are picked or dropped, and Send waits for them. The new-task composer and
 *  a task's follow-up box are both this. */
/** A message's text, kept in this browser until it is sent: a refresh or a
 *  closed tab must not take a long message with it. Keyed by what the draft
 *  is a draft of — a project's new task, or one task's follow-up. */
const DRAFT_PREFIX = 'dex-remote-draft:'

export function readDraft(key: string): string {
  try { return localStorage.getItem(DRAFT_PREFIX + key) ?? '' } catch { return '' }
}

export function writeDraft(key: string, text: string) {
  try {
    if (text) localStorage.setItem(DRAFT_PREFIX + key, text)
    else localStorage.removeItem(DRAFT_PREFIX + key)
  } catch { /* a private window: the draft lasts until the refresh */ }
}

export function MessageBox({ slug, placeholder, rows = 4, className = '', chat = false, extra, draftKey, onSend }: {
  slug: string
  placeholder: string
  rows?: number
  className?: string
  /** One line that grows as it is typed into, icons for Attach and Send, and
   *  Enter sends (Shift+Enter, or Enter on a touch keyboard, is a new line). */
  chat?: boolean
  /** More buttons after Send, in a chat line. */
  extra?: React.ReactNode
  /** Where unsent text is kept in this browser (see `DRAFT_PREFIX`). */
  draftKey: string
  onSend: (text: string, attachments: Attachment[]) => Promise<void>
}) {
  const [text, setText] = useState(() => readDraft(draftKey))
  const type = (value: string) => { setText(value); writeDraft(draftKey, value) }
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
      type(''); setPicked([])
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
            onChange={(e) => type(e.target.value)}
            onKeyDown={(e) => {
              if (e.key !== 'Enter' || e.nativeEvent.isComposing) return
              if (e.metaKey || e.ctrlKey || (!e.shiftKey && !touch)) { e.preventDefault(); void send() }
            }} />
          <button className="primary icon" onClick={() => void send()} disabled={!text.trim() || !!busy || pending}
            aria-label="Send" title={pending ? 'Waiting for uploads' : 'Send'}>
            <svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true" fill="none" stroke="currentColor"
              strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round">
              <path d="M12 19V5" /><path d="m5 12 7-7 7 7" />
            </svg>
          </button>
          {extra}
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
        rows={rows} onChange={(e) => type(e.target.value)}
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
