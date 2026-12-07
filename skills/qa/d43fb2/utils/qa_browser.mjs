// The QA suite's browser flows: dex's web app, driven by Playwright, against a QA dex
// (QA_URL) whose runs are scripted by the fake agent. Prints one JSON line per flow:
// {"id", "ok", "seconds", "comment"}. Run by utils/qa.py (`run_browser`), never alone
// against the operator's dex.
import { createRequire } from 'node:module'

// Playwright comes from dex's own node_modules (an ES module ignores NODE_PATH).
const require = createRequire((process.env.QA_NODE_MODULES || process.cwd() + '/node_modules') + '/')
const { chromium } = require('playwright')

const BASE = process.env.QA_URL
if (!BASE || /:(4317|4318)\b/.test(BASE)) {
  console.error('QA_URL must be a QA dex, not the operator\'s')
  process.exit(2)
}

const api = async (method, path, body) => {
  const r = await fetch(BASE + path, {
    method,
    headers: { 'content-type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  if (!r.ok) throw new Error(`${method} ${path} -> ${r.status} ${(await r.text()).slice(0, 300)}`)
  return r.json()
}
const script = (...steps) => 'QA scripted run.\n\n```dex-fake\n' + JSON.stringify(steps) + '\n```\n'
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
const check = (cond, msg) => { if (!cond) throw new Error(msg) }
// A thread of the default project for one flow, so flows running at once do not share one.
const thread = async (title) => (await api('POST', '/api/threads', { title })).thread
const make = async (title, problem, threadTitle) => {
  const th = await thread(threadTitle)
  return (await api('POST', '/api/tasks', { title, problem, thread_id: th.id })).task
}
// Type into a composer once the app has loaded its threads (before that, Enter goes nowhere).
async function ask(page, placeholder, text) {
  await page.locator('.thread-title').first().waitFor({ timeout: 15000 })
  const box = page.getByPlaceholder(placeholder)
  await until(() => box.isEnabled(), 'the composer to be ready', 15000)
  await box.fill(text)
  await box.press('Enter')
}
// The notifications popover opens by itself when something needs the reader (a plan
// awaiting approval) and covers the thread on a phone: Escape closes it, as a person would.
async function clear(page) {
  await sleep(300)
  if (await page.locator('.notif-head').isVisible()) await page.keyboard.press('Escape')
}
const task = async (id) => (await api('GET', `/api/tasks/${id}`)).task
async function until(fn, what, ms = 30000) {
  const end = Date.now() + ms
  let last
  while (Date.now() < end) {
    last = await fn()
    if (last) return last
    await sleep(250)
  }
  throw new Error(`timed out waiting for ${what}`)
}
const taskUrl = (t) =>
  `${BASE}/?project=${encodeURIComponent(t.project)}&thread=${t.threadId ?? t.thread_id}&task=${t.id}&tab=activity`

const flows = {
  // Three tasks from one message, run side by side, shown as chips in the thread.
  async browser_chat_to_tasks(page) {
    await api('PUT', '/api/settings', { auto_approve: true, task_concurrency: 8 })
    await page.goto(BASE + '/')
    await ask(page, 'Ask for anything. dex works out where it goes.', 'sketch alpha, sketch beta and sketch gamma')
    const run = page.locator('.plan-card button.primary', { hasText: /^Run 3 tasks$/ })
    await run.waitFor({ timeout: 30000 })
    await clear(page)
    await run.click()
    const started = Date.now()
    // Planned tasks run dex's default fake script, which stops on a clarifying question:
    // started is running, waiting on that question, or done.
    let seen = []
    const tasks = await until(async () => {
      const all = (await api('GET', '/api/tasks')).tasks.filter((t) => /sketch/i.test(t.title))
      seen = all.map((t) => `${t.title}: ${t.state}`)
      return all.length === 3 && all.every((t) => t.startedAt && ['running', 'awaiting_input', 'succeeded'].includes(t.state)) && all
    }, 'the three planned tasks to start', 60000).catch((e) => { throw new Error(`${e.message} (${seen.join(', ') || 'none made'})`) })
    const peak = Math.max(...tasks.map((a) => tasks.filter((b) =>
      a.startedAt && b.startedAt && b.startedAt <= a.startedAt && (b.finishedAt ?? 1e12) > a.startedAt).length))
    await page.locator('.task-chip').first().waitFor({ timeout: 15000 })
    const chips = await page.locator('.task-chip').count()
    check(chips >= 1, 'no task chips in the thread')
    check(peak >= 2, `the three tasks ran one after another (peak ${peak})`)
    return `plan card offered 3 tasks; Run started them; ${peak} ran at once; chips shown ` +
      `(${((Date.now() - started) / 1000).toFixed(1)} s)`
  },

  // The task pane: three header rows, the question card, answering from the browser.
  async browser_task_panel(page) {
    const t = await make('QA browser question',
      script({ say: 'looking' }, { ask: 'Which colour?', options: ['Red', 'Blue'] }, { say: 'done' }), 'QA browser panel')
    await until(async () => (await task(t.id)).state === 'awaiting_input', 'the question', 30000)
      .catch(() => null) // the stored state can lag (see state_writes_in_order); the card is what counts
    await page.goto(taskUrl(await task(t.id)))
    const panel = page.locator('.task-panel')
    await panel.waitFor()
    const rows = await panel.locator('.panel-meta > .meta-row').count()
    check(rows === 3, `${rows} header rows, not 3`)
    const card = panel.locator('.feed-card.question:not(.answered)')
    await card.first().waitFor({ timeout: 30000 })
    await sleep(1000) // the history and the live stream have both arrived
    const cards = await card.count()
    const answered = await panel.locator('.feed-card.question.answered').count()
    check(cards === 1 && answered === 0, `the pane shows ${cards} open and ${answered} answered question cards for one question`)
    check((await card.innerText()).includes('Which colour?'), 'question text missing')
    await card.getByRole('button', { name: 'Blue' }).click()
    const done = await until(async () => { const x = await task(t.id); return x.state === 'succeeded' && x },
      'the answered task to finish', 30000)
    const said = (await api('GET', `/api/tasks/${t.id}/events?limit=5000`)).events
      .map((e) => e.delta || e.text || '').join(' ')
    check(said.includes('Blue'), 'the run did not receive the answer')
    await panel.locator('.badge', { hasText: /succeeded|done/i }).first().waitFor({ timeout: 15000 }).catch(() => {})
    return `pane has 3 header rows; question card answered with a click; run read "Blue" (attempt ${done.attempt ?? 1})`
  },

  // Stop asks first: Cancel keeps it running, Stop task stops it.
  async browser_stop_confirm(page) {
    const t = await make('QA browser stop', script({ say: 'working' }, { sleep: 60 }), 'QA browser stop')
    await until(async () => (await task(t.id)).state === 'running', 'the task to run')
    await page.goto(taskUrl(await task(t.id)))
    const stop = page.locator('.task-panel .stop-btn')
    await stop.waitFor()
    const bg = await stop.evaluate((el) => getComputedStyle(el).backgroundColor)
    check(bg === 'rgb(220, 38, 38)', `Stop is ${bg}, not red`)
    await stop.click()
    const modal = page.getByText('Stop this task?')
    await modal.waitFor()
    await page.getByRole('button', { name: 'Cancel', exact: true }).click()
    await sleep(1000)
    check((await task(t.id)).state === 'running', 'Cancel stopped the task')
    await stop.click()
    await page.getByRole('button', { name: 'Stop task' }).click()
    await until(async () => (await task(t.id)).state === 'cancelled', 'the task to stop', 15000)
    return 'Stop is red; the modal\'s Cancel left it running; Stop task cancelled it'
  },

  // On a phone: the task opens full-screen; its ‹ is a step back in the one history
  // (web/src/navigation.ts), so the browser's forward opens the task again.
  async browser_phone_back(page) {
    await page.setViewportSize({ width: 390, height: 844 })
    const th = await thread('QA browser phone')
    await page.goto(`${BASE}/?project=${encodeURIComponent(th.project)}&thread=${th.id}`)
    await ask(page, 'Ask for anything…', 'phone task')
    // A one-task plan in a thread may start by itself; otherwise it offers Run.
    const run = page.locator('.plan-card button.primary', { hasText: /^Run 1 task$/ })
    const chip = page.locator('.task-chip', { hasText: 'phone task' })
    await until(async () => (await run.isVisible()) || (await chip.first().isVisible()), 'the plan or its task', 30000)
    await clear(page)
    if (await run.isVisible()) await run.click()
    const panel = page.locator('.task-panel')
    await sleep(500)
    if (!(await panel.isVisible())) {
      await chip.first().waitFor({ timeout: 15000 })
      await chip.first().click()
    }
    await panel.waitFor({ timeout: 15000 })
    const id = new URL(page.url()).searchParams.get('task')
    check(id, 'the URL does not name the open task')
    await panel.locator('.back-btn').click()
    await until(async () => !(await panel.isVisible()), 'the pane to close', 5000)
    check(await chip.first().isVisible(), 'back did not return to the thread')
    check(!new URL(page.url()).searchParams.get('task'), '‹ left the task in the URL')
    await page.goForward()
    await panel.waitFor({ timeout: 5000 })
    check(new URL(page.url()).searchParams.get('task') === id, 'browser forward opened a different task')
    return 'at 390 px the task opened full-screen; ‹ stepped back to the thread; browser forward reopened it'
  },
}

const browser = await chromium.launch()
try {
  // Parallel, each in its own context, as several people would use one dex.
  const only = process.env.QA_ONLY ? process.env.QA_ONLY.split(',') : Object.keys(flows)
  await Promise.all(only.map(async (id) => {
    const ctx = await browser.newContext({ viewport: { width: 1280, height: 860 } })
    const page = await ctx.newPage()
    const errors = []
    page.on('pageerror', (e) => errors.push(String(e).slice(0, 200)))
    const t0 = Date.now()
    let out
    try {
      const comment = await flows[id](page)
      out = { id, ok: true, comment: errors.length ? `${comment}; page errors: ${errors.join(' | ')}` : comment }
    } catch (e) {
      out = { id, ok: false, comment: `${String(e.message || e).split('\n')[0]}` +
        (errors.length ? `; page errors: ${errors.join(' | ')}` : '') }
      await page.screenshot({ path: `${process.env.QA_SHOTS || '/tmp'}/qa-${id}.png` }).catch(() => {})
    }
    out.seconds = Math.round((Date.now() - t0) / 100) / 10
    console.log(JSON.stringify(out))
    await ctx.close()
  }))
} finally {
  await browser.close()
}
