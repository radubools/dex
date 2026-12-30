import { Suspense, lazy, useEffect, useState } from 'react'
import { adminCommand, designTurns, guideOf, skillDocOf, skillsOf, taskDocOf } from './data'
import type { DesignTurn, Task } from './data'
import type { SkillVersion } from '../../../../web/src/types'

const Markdown = lazy(() => import('../../../../web/src/components/Markdown').then((m) => ({ default: m.Markdown })))

/** What is open: the project's own brief, or one skill's instructions. */
type Target = { kind: 'guide' } | { kind: 'skill'; name: string; version: string }

const same = (a: Target, b: Target) =>
  a.kind === b.kind && (a.kind === 'guide' || a.name === (b as { name: string }).name)

/**
 * A project's standing instructions — the guide and the skills it has on,
 * each with its SKILL.md — and, for an admin, the way to change them: the
 * .md files are editable here, Edit and then Confirm or Cancel. What is
 * saved goes through the admin channel (data.ts): the guide is written on
 * dex's own disk, and a skill's edit publishes a new version of it and
 * activates that version in this project only — the projects still on the
 * version before stay there. The design thread beside it takes what is said
 * as a design task in the project's design thread, the designer answering as
 * its summary. Local dex mirrors the texts (src/dex/remote.py,
 * `mirror_guide`); the picker is the local GuideEditor's, with the Save.
 */
export function GuideView({ project, pollSeconds, admin }: {
  project: string; pollSeconds: number; admin?: boolean
}) {
  const [target, setTarget] = useState<Target>({ kind: 'guide' })
  const [skills, setSkills] = useState<SkillVersion[] | null>(null)
  const [text, setText] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [draft, setDraft] = useState<string | null>(null)
  const [said, setSaid] = useState<{ ok: boolean; text: string } | null>(null)
  const [busy, setBusy] = useState(false)
  const [reloadKey, setReloadKey] = useState(0)
  const [turns, setTurns] = useState<DesignTurn[]>([])
  const [answers, setAnswers] = useState<Record<string, Task | null>>({})
  const [msg, setMsg] = useState('')

  useEffect(() => {
    let live = true
    const load = async () => {
      try {
        const got = await skillsOf(project)
        if (live) { setSkills(got); setError(null) }
      } catch {
        if (live) setSkills((s) => s ?? [])   // a failed read keeps what we had
      }
    }
    void load()
    const timer = setInterval(load, pollSeconds * 1000)
    return () => { live = false; clearInterval(timer) }
  }, [project, pollSeconds])

  useEffect(() => {
    let live = true
    setText(null)
    setError(null)
    const load =
      target.kind === 'guide'
        ? guideOf(project).then((t) => t ?? '')
        : skillDocOf(project, target.name, target.version).then((t) => t ?? '')
    load
      .then((got) => live && setText(got))
      .catch((err: Error) => live && setError(err.message))
    return () => { live = false }
  }, [project, target, reloadKey])

  // The design thread: what was asked and what the designer answered.
  useEffect(() => {
    if (!admin) return
    let live = true
    const load = async () => {
      const t = await designTurns(project)
      if (!live) return
      setTurns(t)
      const docs = await Promise.all(t.map((d) => taskDocOf(project, d.taskId)))
      if (live) setAnswers(Object.fromEntries(t.map((d, i) => [d.taskId, docs[i]])))
    }
    void load()
    const timer = setInterval(() => void load(), Math.max(pollSeconds, 5) * 1000 * 2)
    return () => { live = false; clearInterval(timer) }
  }, [admin, project, pollSeconds, reloadKey])

  const run = async (action: string, args: Record<string, unknown>, note: string): Promise<boolean> => {
    setBusy(true)
    setSaid(null)
    try {
      const r = await adminCommand(project, action, args)
      if (r.status === 'ok') {
        setSaid({ ok: true, text: note })
        setDraft(null)
        setReloadKey((k) => k + 1)
        return true
      }
      setSaid({ ok: false, text: r.error || r.reason || `dex refused (${r.status}).` })
      return false
    } catch (e) {
      setSaid({ ok: false, text: (e as Error).message })
      return false
    } finally {
      setBusy(false)
    }
  }

  const save = () => {
    if (draft === null) return
    if (target.kind === 'guide') {
      void run('guide.save', { project, text: draft }, 'The guide is saved — dex writes it on its disk.')
    } else {
      void run('skill.doc', { project, skill: target.name, version: target.version, text: draft },
        `A new version of ${target.name} is published and active here.`)
    }
  }

  return (
    <section className="guideview" aria-label="Project instructions">
      <nav className="guide-picker">
        <button type="button" className={`guide-pick ${target.kind === 'guide' ? 'on' : ''}`}
          onClick={() => { setTarget({ kind: 'guide' }); setDraft(null) }} title="The project's own brief">
          Guide<span className="guide-pick-version">AGENTS.md</span>
        </button>
        {(skills ?? []).map((skill) => (
          <button key={`${skill.name}@${skill.version}`} type="button"
            className={`guide-pick ${same(target, { kind: 'skill', name: skill.name, version: skill.version }) ? 'on' : ''}`}
            onClick={() => { setTarget({ kind: 'skill', name: skill.name, version: skill.version }); setDraft(null) }}
            title={skill.description || skill.name}>
            {skill.name}<span className="guide-pick-version">v{skill.version}</span>
          </button>
        ))}
      </nav>
      <div className="admin-row">
        {admin && draft === null && (
          <button className="ghost small" onClick={() => setDraft(text ?? '')}>Edit</button>
        )}
        {admin && draft !== null && (
          <>
            <button className="ghost small" disabled={busy} onClick={save}>Confirm</button>
            <button className="ghost small" disabled={busy} onClick={() => setDraft(null)}>Cancel</button>
          </>
        )}
        <span className="small muted">
          {admin
            ? 'The texts every task of the project reads. A guide edit is written on dex’s disk; a skill’s edit publishes a new version and activates it here.'
            : 'Read-only here — this is what every task of the project reads.'}
        </span>
      </div>
      {said && <p className={said.ok ? 'small ok' : 'small error'}>{said.text}</p>}
      <div className="guide-body dex-viewer">
        {error && <p className="error small">{error}</p>}
        {draft !== null ? (
          <textarea className="guide-edit" value={draft} spellCheck={false}
                    onChange={(e) => setDraft(e.target.value)} aria-label="The text, as it would be saved" />
        ) : text === null && !error ? (
          <p className="muted small">Loading…</p>
        ) : text !== null && text === '' ? (
          <p className="muted small">
            {target.kind === 'guide'
              ? 'This project has no guide yet (no AGENTS.md).'
              : 'This skill has no SKILL.md.'}
          </p>
        ) : (
          <Suspense fallback={<p className="muted small">Loading…</p>}>
            <Markdown source={text ?? ''} />
          </Suspense>
        )}
      </div>
      {admin && (
        <div className="guide-design">
          <h3>The design thread</h3>
          <p className="small muted">
            What is said here is a task in the project's design thread — the designer that
            redrafts the guide and the skills. It answers below, as its summary.
          </p>
          <div className="admin-turns">
            {turns.length === 0 && <p className="small muted">Nothing asked yet.</p>}
            {turns.map((t) => {
              const a = answers[t.taskId]
              return (
                <div className="admin-turn" key={t.taskId}>
                  <p className="small muted">{(t.createdBy || 'dex').split('@')[0]} · {t.state}</p>
                  <p className="admin-q">{t.problem}</p>
                  {a?.summary && <p className="admin-a">{a.summary}</p>}
                  {!a?.summary && a?.state !== 'succeeded' && (
                    <p className="small muted">{a ? `waiting (${a.state})…` : 'loading…'}</p>
                  )}
                </div>
              )
            })}
          </div>
          <textarea className="guide-edit" value={msg} spellCheck={false}
                    placeholder="Ask for a change to the guide or the skills…"
                    onChange={(e) => setMsg(e.target.value)} aria-label="A message to the design thread" />
          <div className="admin-row">
            <button className="ghost" disabled={busy || !msg.trim()}
                    onClick={() => {
                      const text = msg.trim()
                      void run('design.message', { project, text }, 'Sent to the design thread.')
                        .then((ok) => { if (ok) setMsg('') })
                    }}>
              Send to the design thread
            </button>
          </div>
        </div>
      )}
    </section>
  )
}
