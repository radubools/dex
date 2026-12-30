import { useCallback, useEffect, useMemo, useState } from 'react'
import {
  adminCommand, adminState, designTurns, guideOf, skillDocOf, taskDocOf,
  type AdminState, type DesignTurn, type Project, type Task,
} from './data'

/**
 * The admin view: the guide with the design thread beside it, the skills and
 * the version each project runs, the settings, and the Firebase user list.
 * For the person the Firebase list calls admin — the shell only offers the
 * view to them.
 *
 * The page is public and dex's database is not, so nothing here writes
 * anything directly: a change is an admin command on the queue (data.ts),
 * run by local dex on its own stores, answered in `adminResults/<id>`; the
 * state read is the mirror under `admin/`. A command that dex refuses — a
 * role that is not admin, a setting the page does not edit — comes back as
 * the answer, and this view says so.
 */

const TABS = [
  ['guide', 'Guide & design'],
  ['skills', 'Skills'],
  ['settings', 'Settings'],
  ['users', 'Users'],
] as const

type Tab = (typeof TABS)[number][0]

/** What a run of one admin command left behind, for the line under the control. */
type Said = { ok: boolean; text: string }

export function AdminView({ project, pollSeconds }: { project: Project; pollSeconds: number }) {
  const slug = project.slug
  const [tab, setTab] = useState<Tab>('guide')
  const [state, setState] = useState<AdminState | null>(null)
  const [missed, setMissed] = useState<string | null>(null)

  const load = useCallback(async () => {
    try {
      const s = await adminState()
      setState(s)
      setMissed(s ? null : 'dex has not mirrored the admin state yet — the first sync after the switch, then every two minutes.')
    } catch (e) {
      setMissed((e as Error).message)
    }
  }, [])

  useEffect(() => { void load() }, [load])
  // The mirror moves on its own cadence; follow it so a change made elsewhere
  // (the local UI, another admin) shows up without a reload.
  useEffect(() => {
    const t = setInterval(() => void load(), Math.max(pollSeconds, 5) * 1000 * 4)
    return () => clearInterval(t)
  }, [load, pollSeconds])

  return (
    <div className="admin">
      <nav className="detail-tabs" role="tablist" aria-label="Admin sections">
        {TABS.map(([id, label]) => (
          <button key={id} role="tab" aria-selected={tab === id} className={tab === id ? 'on' : ''}
                  onClick={() => setTab(id)}>{label}</button>
        ))}
      </nav>
      {missed && <p className="error small">{missed}</p>}
      {!missed && state && tab === 'guide' && <GuideTab slug={slug} pollSeconds={pollSeconds} />}
      {!missed && state && tab === 'skills' && <SkillsTab slug={slug} state={state} onChanged={load} />}
      {!missed && state && tab === 'settings' && <SettingsTab slug={slug} state={state} onChanged={load} />}
      {!missed && state && tab === 'users' && <UsersTab slug={slug} state={state} onChanged={load} />}
    </div>
  )
}

/* ------------------------------------------------------------------- guide */

function GuideTab({ slug, pollSeconds }: { slug: string; pollSeconds: number }) {
  const [text, setText] = useState<string | null>(null)
  const [turns, setTurns] = useState<DesignTurn[]>([])
  const [answers, setAnswers] = useState<Record<string, Task | null>>({})
  const [msg, setMsg] = useState('')
  const [said, setSaid] = useState<Said | null>(null)
  const [busy, setBusy] = useState(false)

  const reload = useCallback(async () => {
    const [guide, t] = await Promise.all([guideOf(slug), designTurns(slug)])
    setText(guide ?? '')
    setTurns(t)
    const docs = await Promise.all(t.map((d) => taskDocOf(slug, d.taskId)))
    setAnswers(Object.fromEntries(t.map((d, i) => [d.taskId, docs[i]])))
  }, [slug])

  useEffect(() => { void reload() }, [reload])
  useEffect(() => {
    const t = setInterval(() => void reload(), Math.max(pollSeconds, 5) * 1000 * 2)
    return () => clearInterval(t)
  }, [reload, pollSeconds])

  const run = async (action: string, args: Record<string, unknown>, then?: () => void) => {
    setBusy(true)
    setSaid(null)
    try {
      const r = await adminCommand(slug, action, args)
      setSaid(r.status === 'ok'
        ? { ok: true, text: 'dex answered: ok.' }
        : { ok: false, text: r.error || r.reason || `dex refused (${r.status}).` })
      if (r.status === 'ok') await reload()
      then?.()
    } catch (e) {
      setSaid({ ok: false, text: (e as Error).message })
    } finally {
      setBusy(false)
    }
  }

  return (
    <>
      <div className="admin-cols">
      <section className="admin-col">
        <h3>The guide, as dex's tasks read it</h3>
        <textarea className="admin-guide" value={text ?? ''} spellCheck={false}
                  onChange={(e) => setText(e.target.value)} />
        <div className="admin-row">
          <button className="ghost" disabled={busy || text === null}
                  onClick={() => void run('guide.save', { project: slug, text: text ?? '' })}>
            Save the guide
          </button>
          <span className="small muted">Saving publishes a command; dex writes the file on its disk.</span>
        </div>
      </section>
      <section className="admin-col">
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
                <p className="small muted">
                  {(t.createdBy || 'dex').split('@')[0]} · {t.state}
                </p>
                <p className="admin-q">{t.problem}</p>
                {a?.summary && <p className="admin-a">{a.summary}</p>}
                {!a?.summary && a?.state !== 'succeeded' && (
                  <p className="small muted">{a ? `waiting (${a.state})…` : 'loading…'}</p>
                )}
              </div>
            )
          })}
        </div>
        <textarea className="admin-guide" value={msg} spellCheck={false}
                  placeholder="Ask for a change to the guide or the skills…"
                  onChange={(e) => setMsg(e.target.value)} />
        <div className="admin-row">
          <button className="ghost" disabled={busy || !msg.trim()}
                  onClick={() => void run('design.message', { project: slug, text: msg.trim() }, () => setMsg(''))}>
            Send to the design thread
          </button>
        </div>
      </section>
      </div>
      {said && <p className={said.ok ? 'small ok' : 'small error'}>{said.text}</p>}
    </>
  )
}

/* ------------------------------------------------------------------ skills */

function SkillsTab({ slug, state, onChanged }: {
  slug: string; state: AdminState; onChanged: () => void
}) {
  const [chosen, setChosen] = useState<Record<string, string>>({})
  const [doc, setDoc] = useState<{ skill: string; text: string } | null>(null)
  const [said, setSaid] = useState<Said | null>(null)
  const [busy, setBusy] = useState(false)

  const versions = state.skills.versions
  const served = state.projects.served
  const names = useMemo(() => Object.keys(versions).sort(), [versions])

  const setSkill = async (skill: string, project: string, version: string) => {
    setBusy(true)
    setSaid(null)
    try {
      const r = await adminCommand(slug, 'skill.set', { project, skill, version })
      setSaid(r.status === 'ok' ? { ok: true, text: `${skill} ${version ? `at ${version}` : 'off'} for ${project}.` }
        : { ok: false, text: r.error || r.reason || `dex refused (${r.status}).` })
      if (r.status === 'ok') onChanged()
    } catch (e) {
      setSaid({ ok: false, text: (e as Error).message })
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="admin-col">
      <h3>Skills, and the version each served project runs</h3>
      <p className="small muted">
        A version is a published copy: enabling one moves that project onto it. The
        guide and the skills' docs the page shows are the ones mirrored from disk.
      </p>
      {names.map((name) => {
        const vs = versions[name] ?? []
        const current = chosen[name] ?? vs[0]?.version ?? ''
        return (
          <div className="admin-skill" key={name}>
            <div className="admin-row">
              <b>{name}</b>
              <select value={current} onChange={(e) => setChosen({ ...chosen, [name]: e.target.value })}
                      aria-label={`${name} version`}>
                {vs.map((v) => <option key={v.version} value={v.version}>{v.version}</option>)}
              </select>
              <button className="ghost small"
                      onClick={() => void skillDocOf(slug, name, current).then((t) => setDoc({ skill: name, text: t ?? '' }))}>
                docs
              </button>
            </div>
            <div className="admin-row">
              {served.map((p) => {
                const on = (state.skills.projects[p] ?? {})[name]
                return (
                  <label key={p} className="admin-check">
                    <input type="checkbox" checked={!!on} disabled={busy}
                           onChange={(e) => void setSkill(name, p, e.target.checked ? current : '')} />
                    {p}{on ? ` @ ${on}` : ''}
                  </label>
                )
              })}
              {served.length === 0 && <span className="small muted">No served project to enable it for.</span>}
            </div>
          </div>
        )
      })}
      {names.length === 0 && <p className="small muted">No skills mirrored yet.</p>}
      {doc && (
        <section className="admin-doc">
          <div className="admin-row">
            <b>{doc.skill}</b>
            <button className="ghost small" onClick={() => setDoc(null)}>close</button>
          </div>
          <pre>{doc.text}</pre>
        </section>
      )}
      {said && <p className={said.ok ? 'small ok' : 'small error'}>{said.text}</p>}
    </div>
  )
}

/* ---------------------------------------------------------------- settings */

const CHECKED = ['auto_approve', 'auto_route', 'auto_compact', 'compact_follow_ups', 'utility_proposals']
const NUMBERS = ['task_concurrency', 'chat_concurrency']
const TEXTS = ['model', 'effort']

function SettingsTab({ slug, state, onChanged }: {
  slug: string; state: AdminState; onChanged: () => void
}) {
  const [said, setSaid] = useState<Said | null>(null)
  const [busy, setBusy] = useState(false)
  const global = state.settings.global
  const projects = state.settings.projects

  const set = async (key: string, value: unknown) => {
    setBusy(true)
    setSaid(null)
    try {
      const r = await adminCommand(slug, 'setting.set', { key, value })
      setSaid(r.status === 'ok' ? { ok: true, text: `${key} set.` }
        : { ok: false, text: r.error || r.reason || `dex refused (${r.status}).` })
      if (r.status === 'ok') onChanged()
    } catch (e) {
      setSaid({ ok: false, text: (e as Error).message })
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="admin-col">
      <h3>Settings</h3>
      <p className="small muted">
        The keys the local API edits, on dex's database through the admin channel.
        A project's remote switch wakes the bridge on its next tick.
      </p>
      {TEXTS.map((key) => (
        <label className="admin-row" key={key}>
          {key}
          <input className="answer-input" defaultValue={String(global[key] ?? '')} disabled={busy}
                 onBlur={(e) => { if (e.target.value !== String(global[key] ?? '')) void set(key, e.target.value) }} />
        </label>
      ))}
      {NUMBERS.map((key) => (
        <label className="admin-row" key={key}>
          {key}
          <input className="answer-input" type="number" defaultValue={String(global[key] ?? '')} disabled={busy}
                 onBlur={(e) => { if (e.target.value !== String(global[key] ?? '')) void set(key, Number(e.target.value)) }} />
        </label>
      ))}
      {CHECKED.map((key) => (
        <label className="admin-check" key={key}>
          <input type="checkbox" checked={!!global[key]} disabled={busy}
                 onChange={(e) => void set(key, e.target.checked)} />
          {key}
        </label>
      ))}
      <h3>Per project</h3>
      {Object.entries(projects).map(([p, info]) => (
        <div className="admin-skill" key={p}>
          <div className="admin-row">
            <b>{p}</b>
            <input className="answer-input" defaultValue={info.model ?? ''} disabled={busy}
                   placeholder="model override" aria-label={`${p} model`}
                   onBlur={(e) => { if (e.target.value !== (info.model ?? '')) void set(`model:${p}`, e.target.value || null) }} />
            <label className="admin-check">
              <input type="checkbox" checked={info.remote} disabled={busy}
                     onChange={(e) => void set(`remote:${p}`, e.target.checked)} />
              served on dex-remote
            </label>
          </div>
        </div>
      ))}
      {said && <p className={said.ok ? 'small ok' : 'small error'}>{said.text}</p>}
    </div>
  )
}

/* ------------------------------------------------------------------- users */

function UsersTab({ slug, state, onChanged }: {
  slug: string; state: AdminState; onChanged: () => void
}) {
  const [said, setSaid] = useState<Said | null>(null)
  const [busy, setBusy] = useState(false)
  const [email, setEmail] = useState('')
  const [role, setRole] = useState<'user' | 'admin'>('user')
  const [grants, setGrants] = useState<string[]>([])
  const slugs = useMemo(() => Object.keys(state.settings.projects).sort(), [state.settings.projects])

  const send = async (action: string, args: Record<string, unknown>, note: string) => {
    setBusy(true)
    setSaid(null)
    try {
      const r = await adminCommand(slug, action, args)
      setSaid(r.status === 'ok' ? { ok: true, text: note } : { ok: false, text: r.error || r.reason || `dex refused (${r.status}).` })
      if (r.status === 'ok') onChanged()
    } catch (e) {
      setSaid({ ok: false, text: (e as Error).message })
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="admin-col">
      <h3>Who may use dex-remote</h3>
      <p className="small muted">
        The Firebase user list: a role and the projects the grants name. Removing a
        person takes their send permission at the next sync of the topic's publishers.
      </p>
      {Object.entries(state.users).sort(([a], [b]) => a.localeCompare(b)).map(([who, u]) => (
        <div className="admin-skill" key={who}>
          <div className="admin-row">
            <b>{who}</b>
            <select value={u.role ?? 'user'} disabled={busy} aria-label={`${who} role`}
                    onChange={(e) => void send('user.set', { email: who, role: e.target.value }, `${who} is ${e.target.value} now.`)}>
              <option value="user">user</option>
              <option value="admin">admin</option>
            </select>
            <button className="ghost small" disabled={busy}
                    onClick={() => {
                      if (window.confirm(`Remove ${who} from dex-remote?`)) {
                        void send('user.remove', { email: who }, `${who} removed.`)
                      }
                    }}>
              remove
            </button>
          </div>
          <div className="admin-row">
            {slugs.map((p) => (
              <label className="admin-check" key={p}>
                <input type="checkbox" checked={(u.projects ?? []).includes(p)} disabled={busy}
                       onChange={(e) => {
                         const next = e.target.checked
                           ? [...(u.projects ?? []), p]
                           : (u.projects ?? []).filter((x) => x !== p)
                         void send('user.set', { email: who, projects: next }, `${who}'s grants updated.`)
                       }} />
                {p}
              </label>
            ))}
          </div>
        </div>
      ))}
      <h3>Add someone</h3>
      <div className="admin-row">
        <input className="answer-input" type="email" placeholder="name@example.com" value={email}
               onChange={(e) => setEmail(e.target.value)} aria-label="new user email" />
        <select value={role} onChange={(e) => setRole(e.target.value as 'user' | 'admin')} aria-label="new user role">
          <option value="user">user</option>
          <option value="admin">admin</option>
        </select>
        <button className="ghost" disabled={busy || !email.trim()}
                onClick={() => void send('user.set', { email: email.trim(), role, projects: grants }, `${email.trim()} added.`)}>
          add
        </button>
      </div>
      <div className="admin-row">
        {slugs.map((p) => (
          <label className="admin-check" key={p}>
            <input type="checkbox" checked={grants.includes(p)}
                   onChange={(e) => setGrants(e.target.checked ? [...grants, p] : grants.filter((x) => x !== p))} />
            {p}
          </label>
        ))}
      </div>
      {said && <p className={said.ok ? 'small ok' : 'small error'}>{said.text}</p>}
    </div>
  )
}
