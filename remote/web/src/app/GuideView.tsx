import { Suspense, lazy, useEffect, useState } from 'react'
import { guideOf, skillDocOf, skillsOf } from './data'
import type { SkillVersion } from '../../../../web/src/types'

const Markdown = lazy(() => import('../../../../web/src/components/Markdown').then((m) => ({ default: m.Markdown })))

/** What is open: the project's own brief, or one skill's instructions. */
type Target = { kind: 'guide' } | { kind: 'skill'; name: string; version: string }

const same = (a: Target, b: Target) =>
  a.kind === b.kind && (a.kind === 'guide' || a.name === (b as { name: string }).name)

/**
 * A project's standing instructions — the guide and the skills it has on,
 * each with its SKILL.md — read-only. Local dex mirrors the texts
 * (src/dex/remote.py, `mirror_guide`); editing stays in dex, as it is there
 * that a skill's doc is published as a new version. The picker is the local
 * GuideEditor's, without the Save.
 */
export function GuideView({ project, pollSeconds }: { project: string; pollSeconds: number }) {
  const [target, setTarget] = useState<Target>({ kind: 'guide' })
  const [skills, setSkills] = useState<SkillVersion[] | null>(null)
  const [text, setText] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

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
  }, [project, target])

  return (
    <section className="guideview" aria-label="Project instructions">
      <nav className="guide-picker">
        <button type="button" className={`guide-pick ${target.kind === 'guide' ? 'on' : ''}`}
          onClick={() => setTarget({ kind: 'guide' })} title="The project's own brief">
          Guide<span className="guide-pick-version">AGENTS.md</span>
        </button>
        {(skills ?? []).map((skill) => (
          <button key={`${skill.name}@${skill.version}`} type="button"
            className={`guide-pick ${same(target, { kind: 'skill', name: skill.name, version: skill.version }) ? 'on' : ''}`}
            onClick={() => setTarget({ kind: 'skill', name: skill.name, version: skill.version })}
            title={skill.description || skill.name}>
            {skill.name}<span className="guide-pick-version">v{skill.version}</span>
          </button>
        ))}
      </nav>
      <p className="guide-note muted small">
        Read-only here — editing happens in dex itself. This is what every task of the project reads.
      </p>
      <div className="guide-body dex-viewer">
        {error && <p className="error small">{error}</p>}
        {text === null && !error && <p className="muted small">Loading…</p>}
        {text !== null && text === '' && (
          <p className="muted small">
            {target.kind === 'guide'
              ? 'This project has no guide yet (no AGENTS.md).'
              : 'This skill has no SKILL.md.'}
          </p>
        )}
        {text !== null && text !== '' && (
          <Suspense fallback={<p className="muted small">Loading…</p>}>
            <Markdown source={text} />
          </Suspense>
        )}
      </div>
    </section>
  )
}
