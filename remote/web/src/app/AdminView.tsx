import { useCallback, useEffect, useMemo, useState } from 'react'
import { ModelPicker } from '../../../../web/src/components/ModelPicker'
import { MultiSelect } from './MultiSelect'
import {
  adminCommand, adminState, skillDocOf,
  type AdminState, type Project,
} from './data'

/**
 * The admin view: the skills and the version each project runs, the settings,
 * and the Firebase user list. For the person the Firebase list calls admin —
 * the shell only offers the view to them.
 *
 * The page is public and dex's database is not, so nothing here writes
 * anything directly: a change is an admin command on the queue (data.ts),
 * run by local dex on its own stores, answered in `adminResults/<id>`; the
 * state read is the mirror under `admin/`. A command that dex refuses — a
 * role that is not admin, a setting the page does not edit — comes back as
 * the answer, and this view says so.
 *
 * The guide and the design thread are not here: the guide is edited where it
 * is read, in the Guide view (AdminView's earlier tabs moved there).
 */

const TABS = [
  ['skills', 'Skills'],
  ['settings', 'Settings'],
  ['users', 'Users'],
] as const

type Tab = (typeof TABS)[number][0]

/** What a run of one admin command left behind, for the line under the control. */
type Said = { ok: boolean; text: string }

export function AdminView({ project, pollSeconds }: { project: Project; pollSeconds: number }) {
  const slug = project.slug
  const [tab, setTab] = useState<Tab>('skills')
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
      {!missed && state && tab === 'skills' && <SkillsTab slug={slug} state={state} onChanged={load} />}
      {!missed && state && tab === 'settings' && <SettingsTab slug={slug} state={state} onChanged={load} />}
      {!missed && state && tab === 'users' && <UsersTab slug={slug} state={state} onChanged={load} />}
    </div>
  )
}

/* ------------------------------------------------------------------ skills */

function SkillsTab({ slug, state, onChanged }: {
  slug: string; state: AdminState; onChanged: () => void
}) {
  const [query, setQuery] = useState('')
  const [chosen, setChosen] = useState<Record<string, string>>({})
  const [doc, setDoc] = useState<{ skill: string; text: string } | null>(null)
  const [said, setSaid] = useState<Said | null>(null)
  const [busy, setBusy] = useState(false)

  const versions = state.skills.versions
  const served = state.projects.served
  const names = useMemo(
    () => Object.keys(versions).sort().filter((n) => n.includes(query.trim().toLowerCase())),
    [versions, query],
  )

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

  /** The dropdown is the truth in one gesture: what it now holds is on, what
   *  it let go is off — each at the version the row's picker names. */
  const setProjects = async (skill: string, next: string[]) => {
    const on = Object.entries(state.skills.projects).flatMap(([p, skills]) =>
      skills[skill] ? [p] : [])
    const version = chosen[skill] || versions[skill]?.[0]?.version || ''
    for (const p of next.filter((p) => !on.includes(p))) await setSkill(skill, p, version)
    for (const p of on.filter((p) => !next.includes(p))) await setSkill(skill, p, '')
  }

  return (
    <div className="admin-col">
      <h3>Skills, and the projects that run them</h3>
      <input className="answer-input admin-search" type="search" placeholder="Narrow the skills…"
             value={query} onChange={(e) => setQuery(e.target.value)} aria-label="Search skills" />
      <p className="small muted">
        A version is a published copy: a project runs the version named beside it.
        The guide and the skills' docs are edited in the Guide view.
      </p>
      {names.map((name) => {
        const vs = versions[name] ?? []
        const current = chosen[name] ?? vs[0]?.version ?? ''
        const on = served.filter((p) => (state.skills.projects[p] ?? {})[name])
        return (
          <div className="admin-skill" key={name}>
            <div className="admin-row">
              <b>{name}</b>
              <select value={current} onChange={(e) => setChosen({ ...chosen, [name]: e.target.value })}
                      aria-label={`${name} version`}>
                {vs.map((v) => <option key={v.version} value={v.version}>{v.version}</option>)}
              </select>
              <MultiSelect label="projects" options={served.map((p) => ({ value: p }))}
                           chosen={on} onChange={(next) => void setProjects(name, next)}
                           empty="no project" />
              <button className="ghost small"
                      onClick={() => void skillDocOf(slug, name, current).then((t) => setDoc({ skill: name, text: t ?? '' }))}>
                docs
              </button>
            </div>
          </div>
        )
      })}
      {names.length === 0 && <p className="small muted">No skill matches that.</p>}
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

const SWITCHES: [string, string, string, boolean][] = [
  ['auto_approve', 'Auto-approve', 'Grant every tool approval without asking', false],
  ['utility_proposals', 'Utility proposals', "Let a task ask to share a helper in the project's utils/; runs tasks one at a time", true],
  ['auto_route', 'Route messages automatically', 'Move a message to the task or thread it seems to belong in; off keeps it where you typed it', false],
  ['auto_compact', 'Auto-compact follow-ups', 'A follow-up to a task that succeeded starts from a summary of its session instead of all of it', false],
  ['compact_follow_ups', 'Start follow-ups from the summary', 'A note on a task that succeeded starts a fresh session from its closing summary and changed files', false],
]

function Stepper({ value, onChange }: { value: number; onChange: (v: number) => void }) {
  return (
    <div className="stepper">
      <button onClick={() => onChange(Math.max(1, value - 1))} disabled={value <= 1} aria-label="Fewer">−</button>
      <span>{value}</span>
      <button onClick={() => onChange(Math.min(16, value + 1))} disabled={value >= 16} aria-label="More">+</button>
    </div>
  )
}

function SettingsTab({ slug, state, onChanged }: {
  slug: string; state: AdminState; onChanged: () => void
}) {
  const [said, setSaid] = useState<Said | null>(null)
  const [busy, setBusy] = useState(false)
  const global = state.settings.global
  const projects = state.settings.projects
  const models = state.settings.models ?? []
  const defaultModel = state.settings.defaultModel ?? ''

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
    <div className="admin-col menu-sheet-inner">
      <h3>Settings</h3>
      <p className="small muted">
        The keys the local API edits, on dex's database through the admin channel.
        A project's remote switch wakes the bridge on its next tick.
      </p>
      {SWITCHES.map(([key, title, note, on]) => (
        <label className="menu-row toggle" key={key}>
          <span>{title}<small>{note}</small></span>
          <input type="checkbox" role="switch" checked={global[key] === undefined ? on : global[key] === true}
                 disabled={busy} onChange={(e) => void set(key, e.target.checked)} />
        </label>
      ))}
      <div className="menu-row">
        <span>Tasks at once<small>How many tasks run side by side</small></span>
        <Stepper value={Number(global.task_concurrency ?? 3)}
                 onChange={(v) => void set('task_concurrency', v)} />
      </div>
      <div className="menu-row">
        <span>Chats at once<small>Planning and design turns run against this, apart from tasks</small></span>
        <Stepper value={Number(global.chat_concurrency ?? 3)}
                 onChange={(v) => void set('chat_concurrency', v)} />
      </div>
      <div className="menu-row column">
        <span>Model<small>Applies to new tasks; running work keeps its model</small></span>
        <ModelPicker label="Model" models={models} value={String(global.model ?? '')}
                     onChange={(model) => void set('model', model)}
                     unset={`Default (${defaultModel})`} withNote />
      </div>
      <div className="menu-row column">
        <span>Thinking effort<small>How hard a task thinks before acting; applies to new tasks</small></span>
        <select value={String(global.effort ?? '')} disabled={busy} aria-label="Thinking effort"
                onChange={(e) => void set('effort', e.target.value)}>
          <option value="">Default ({defaultModel ? 'deployment default' : ''})</option>
          {(state.settings.efforts ?? []).map((e) => (
            <option key={e.id} value={e.id}>{e.label} — {e.note}</option>
          ))}
        </select>
      </div>
      <div className="menu-row">
        <span>Animation speed<small>Default playback for every animation</small></span>
        <div className="segmented">
          {[0.5, 1, 2, 4].map((s) => (
            <button key={s} disabled={busy} className={Number(global.animation_speed ?? 1) === s ? 'on' : ''}
                    onClick={() => void set('animation_speed', s)}>{s}×</button>
          ))}
        </div>
      </div>
      <h3>Per project</h3>
      {Object.entries(projects).map(([p, info]) => (
        <div className="admin-skill" key={p}>
          <div className="menu-row column">
            <span>Model for <code>{p}</code><small>Overrides the global choice for this project</small></span>
            <ModelPicker key={p} label={`Model for ${p}`} models={models}
                         value={info.model ?? ''}
                         onChange={(model) => void set(`model:${p}`, model || null)}
                         inherit={models.find((m) => m.id === (global.model || defaultModel))?.label
                           ?? String(global.model ?? defaultModel)} />
          </div>
          <label className="menu-row toggle">
            <span>Take tasks from dex-remote for <code>{p}</code><small>Off by default; on, dex polls this project's queue and runs what people authorised for it send</small></span>
            <input type="checkbox" role="switch" checked={info.remote} disabled={busy}
                   onChange={(e) => void set(`remote:${p}`, e.target.checked)} />
          </label>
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
            <MultiSelect label="projects" options={slugs.map((p) => ({ value: p }))}
                         chosen={u.projects ?? []} empty="no project"
                         onChange={(next) => void send('user.set', { email: who, projects: next }, `${who}'s grants updated.`)} />
            <button className="ghost small" disabled={busy}
                    onClick={() => {
                      if (window.confirm(`Remove ${who} from dex-remote?`)) {
                        void send('user.remove', { email: who }, `${who} removed.`)
                      }
                    }}>
              remove
            </button>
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
        <MultiSelect label="projects" options={slugs.map((p) => ({ value: p }))}
                     chosen={grants} empty="no project" onChange={setGrants} />
        <button className="ghost" disabled={busy || !email.trim()}
                onClick={() => void send('user.set', { email: email.trim(), role, projects: grants }, `${email.trim()} added.`)}>
          add
        </button>
      </div>
      {said && <p className={said.ok ? 'small ok' : 'small error'}>{said.text}</p>}
    </div>
  )
}
