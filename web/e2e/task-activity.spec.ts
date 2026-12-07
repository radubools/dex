// A task's activity (web/src/components/TaskPanel.tsx): it opens at its end,
// even when its history arrives after the panel opened, and ⤒ ⤓ jump to its
// start and end. The API is answered in the browser from fixtures.
//
//   npx playwright test --config web/playwright.config.ts
import { expect, test, type Page } from '@playwright/test'
import { formatContextTokens } from '../src/contextTokens'

const now = 1_760_000_000
const task = {
  id: 'task-a', threadId: 't1', title: 'Build the widget', slug: 'widget', problem: 'Make it.', state: 'succeeded',
  activity: null, createdAt: now, startedAt: now, finishedAt: now, error: null, costUsd: 0.1, turns: 3,
  outputDir: 'alpha/widget', artifacts: [], pending: [], attempt: 1, parentId: null, sessionId: null, resumedFrom: null,
  outputSlug: 'widget', project: 'alpha', model: null, costIsEstimate: false, canResume: false, canRerun: true,
  canRestart: false, canPause: false, canContinue: false, canArchive: true,
}
const thread = { id: 't1', title: 'Widgets', project: 'alpha', kind: 'chat', createdAt: now, updatedAt: now, messageCount: 1, taskIds: ['task-a'] }
// Enough activity to scroll several screens.
const events = Array.from({ length: 80 }, (_, i) => ({
  type: 'text', taskId: 'task-a', seq: i + 1, ts: now + i,
  text: `Step ${i + 1}: the agent wrote a paragraph long enough to wrap onto a second line in the panel.`,
}))

/** Changes to the task, and events before its activity, for one test (reset after it). */
let patch: Record<string, unknown> = {}
let lead: unknown[] = []
test.afterEach(() => { patch = {}; lead = [] })
const current = () => ({ ...task, ...patch })

function answer(p: string, file?: string | null): unknown {
  if (p === '/api/auth/me') return { state: 'open', user: null, googleEnabled: false, passwordEnabled: false }
  if (p === '/api/health') return { ok: true, workspace: '', assetsDir: '', model: 'test', concurrency: 1, manim: true, autoApprove: false, authenticated: true, running: 0, queued: 0 }
  if (p === '/api/settings') return { settings: { auto_approve: false }, costs: { day: 0, week: 0, month: 0, all_time: 0 } }
  if (p === '/api/tasks') return { tasks: [current()] }
  if (p === '/api/tasks/task-a') return { task: current() }
  if (p === '/api/tasks/task-a/messages') return { messages: [] }
  if (p === '/api/projects') return { projects: [{ slug: 'alpha', name: 'Alpha', description: '', createdAt: now, updatedAt: now, threads: 1, tasks: 1 }], default: 'alpha' }
  if (p === '/api/threads') return { threads: [thread] }
  if (p === '/api/threads/t1') return { thread: { ...thread, messages: [{ id: 'm1', role: 'dex', kind: 'tasks', text: 'Started 1 task', data: { tasks: [current()] }, ts: now }] }, tasks: [current()] }
  if (p === '/api/packages') return { packages: [] }
  if (/\/skills$/.test(p)) return { skills: [] }
  // A file the viewer opens: text, as the server sends a .md.
  if (p === '/api/assets' && file) return { kind: 'file', path: file, ext: '.md', content: '# Report\n\nAll good.' }
  return { ok: true }
}

async function open(page: Page) {
  await page.route('**/api/**', async (route) => {
    const p = new URL(route.request().url()).pathname
    if (p === '/api/events') return route.fulfill({ status: 200, contentType: 'text/event-stream', body: '' })
    // The history comes late, as it does from a busy server.
    if (p === '/api/tasks/task-a/events') {
      await new Promise((r) => setTimeout(r, 600))
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ taskId: 'task-a', events: [...lead, ...events] }) })
    }
    return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(answer(p, new URL(route.request().url()).searchParams.get('path'))) })
  })
  await page.goto('/?project=alpha&thread=t1')
  await page.locator('.task-chip', { hasText: 'Build the widget' }).first().click()
}

const body = (page: Page) => page.locator('.task-panel .panel-body')
const fromEnd = (page: Page) => body(page).evaluate((el) => el.scrollHeight - el.scrollTop - el.clientHeight)
const fromTop = (page: Page) => body(page).evaluate((el) => el.scrollTop)

test('the activity opens at its end, even when it arrives late, and ⤒ ⤓ jump to its start and end', async ({ page }) => {
  await open(page)
  await expect(page.locator('.task-panel .feed')).toContainText('Step 80')
  await expect.poll(() => fromEnd(page)).toBeLessThan(4)
  expect(await body(page).evaluate((el) => el.scrollHeight > el.clientHeight * 2)).toBe(true)

  await page.getByRole('button', { name: 'Scroll to the top' }).click()
  await expect.poll(() => fromTop(page)).toBe(0)
  await page.getByRole('button', { name: 'Scroll to the bottom' }).click()
  await expect.poll(() => fromEnd(page)).toBeLessThan(4)
})

test('scrolling up stops it following the end', async ({ page }) => {
  await open(page)
  await expect.poll(() => fromEnd(page)).toBeLessThan(4)
  await body(page).evaluate((el) => el.scrollTo({ top: 100 }))
  // The panel growing (here: a wider-to-narrower relayout) does not pull it back down.
  await page.setViewportSize({ width: 1180, height: 800 })
  await page.waitForTimeout(300)
  expect(await fromTop(page)).toBeLessThan(400)
})

// How full the context window is, just before the cost in the panel's header
// (web/src/contextTokens.ts): thousands rounded up, and live from the cost event.
test('context tokens read as thousands, rounded up', () => {
  expect(formatContextTokens(null)).toBeNull()
  expect(formatContextTokens(undefined)).toBeNull()
  expect(formatContextTokens(0)).toBeNull()
  expect(formatContextTokens(1)).toBe('1k')
  expect(formatContextTokens(1000)).toBe('1k')
  expect(formatContextTokens(1001)).toBe('2k')
  expect(formatContextTokens(11_200)).toBe('12k')
})

test('the header shows the context size before the cost, and follows the cost event', async ({ page }) => {
  const running = { ...task, state: 'running', finishedAt: null, costUsd: 0.43, costIsEstimate: true, contextTokens: 11_200, canPause: true }
  let streams = 0
  await page.route('**/api/**', async (route) => {
    const p = new URL(route.request().url()).pathname
    if (p === '/api/events') {
      // The first connection is quiet; the reconnect brings the next model call.
      const body = streams++ === 0 ? '' : `data: ${JSON.stringify({
        type: 'cost', taskId: 'task-a', seq: 500, ts: now + 1, costUsd: 0.51, estimate: true, contextTokens: 20_001,
      })}\n\n`
      return route.fulfill({ status: 200, contentType: 'text/event-stream', body })
    }
    if (p === '/api/tasks/task-a/events') {
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ taskId: 'task-a', events: [] }) })
    }
    const data = p === '/api/tasks' ? { tasks: [running] }
      : p === '/api/tasks/task-a' ? { task: running }
      : p === '/api/threads/t1' ? { thread: { ...thread, messages: [] }, tasks: [running] }
      : answer(p)
    return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(data) })
  })
  await page.goto('/?project=alpha&thread=t1')
  await page.locator('.task-chip', { hasText: 'Build the widget' }).first().click()

  const meta = page.locator('.task-panel .panel-meta')
  // Right before the cost: '12k · $0.430'.
  await expect(meta.locator('.context-tokens')).toHaveText('12k ·')
  await expect(meta.locator('.context-tokens + span')).toHaveText('$0.430~')
  await expect(meta.locator('.context-tokens')).toHaveText('21k ·', { timeout: 10_000 })
  await expect(meta.locator('.context-tokens + span')).toHaveText('$0.510~')
})

// The panel covers the page on a phone; the header row is the same one, and
// must still show the context size where it can be seen.
test.describe('on a phone', () => {
  test.use({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true })

  test('the header shows the context size before the cost', async ({ page }) => {
    const finished = { ...task, costUsd: 4.587, contextTokens: 153_851 }
    await page.route('**/api/**', async (route) => {
      const p = new URL(route.request().url()).pathname
      if (p === '/api/events') return route.fulfill({ status: 200, contentType: 'text/event-stream', body: '' })
      if (p === '/api/tasks/task-a/events') {
        return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ taskId: 'task-a', events: [] }) })
      }
      const data = p === '/api/tasks' ? { tasks: [finished] }
        : p === '/api/tasks/task-a' ? { task: finished }
        : p === '/api/threads/t1' ? { thread: { ...thread, messages: [{ id: 'm1', role: 'dex', kind: 'tasks', text: 'Started 1 task', data: { tasks: [finished] }, ts: now }] }, tasks: [finished] }
        : answer(p)
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(data) })
    })
    await page.goto('/?project=alpha&thread=t1')
    await page.locator('.task-chip', { hasText: 'Build the widget' }).first().click()

    const tokens = page.locator('.task-panel .panel-meta .context-tokens')
    await expect(tokens).toBeInViewport()
    await expect(tokens).toHaveText('154k ·')
    await expect(page.locator('.task-panel .panel-meta .context-tokens + span')).toHaveText('$4.587')
  })
})

test('no usage yet shows no context size', async ({ page }) => {
  await open(page)
  await expect(page.locator('.task-panel .panel-meta')).toContainText('$0.100')
  await expect(page.locator('.task-panel .context-tokens')).toHaveCount(0)
})

test('the activity starts with the brief the task was given; a long one opens folded', async ({ page }) => {
  await open(page)
  const brief = page.locator('.task-panel .task-brief')
  await expect(brief).toContainText('Brief')
  await expect(brief).toContainText('Make it.')
  await expect(page.locator('.task-panel .task-brief-toggle')).toHaveCount(0)
  // Above everything the agent did.
  await expect(page.locator('.task-panel .feed > *').first()).toHaveClass(/task-brief/)
})

test('a long brief opens folded and unfolds', async ({ page }) => {
  patch = { problem: Array.from({ length: 40 }, (_, i) => `Line ${i + 1} of a long brief.`).join('\n\n') }
  await open(page)
  const brief = page.locator('.task-panel .task-brief')
  await expect(brief).toHaveClass(/folded/)
  // Measured once the brief is rendered as Markdown (it loads lazily), not its plain-text stand-in.
  await expect(brief.locator('.task-brief-body p')).toHaveCount(40)
  const height = await brief.evaluate((el) => el.getBoundingClientRect().height)
  await page.getByRole('button', { name: 'Show all' }).click()
  await expect(brief).not.toHaveClass(/folded/)
  expect(await brief.evaluate((el) => el.getBoundingClientRect().height)).toBeGreaterThan(height * 1.5)
  await expect(brief).toContainText('Line 40 of a long brief.')
})

test('a follow-up shows the message that started it, not the brief again', async ({ page }) => {
  patch = { attempt: 2, problem: 'Make it.\n\nThe operator asked: bigger.' }
  lead = [{ type: 'task_message', taskId: 'task-a', seq: 0, ts: now,
    message: { id: 'task-a-note-0', body: 'Make it bigger.', delivered: true, createdAt: now } }]
  await open(page)
  await expect(page.locator('.task-panel .feed')).toContainText('Make it bigger.')
  await expect(page.locator('.task-panel .task-brief')).toHaveCount(0)
})

test('a tool step shows the title the server gave it and opens to the exact call', async ({ page }) => {
  const A = '/Users/me/dex/assets/alpha/widget'
  const tool = (seq: number, name: string, title: string, input: unknown) => [
    { type: 'tool', taskId: 'task-a', seq, ts: now, id: `tool-${seq}`, name, title, input },
    { type: 'tool_result', taskId: 'task-a', seq: seq + 0.5, ts: now, id: `tool-${seq}`, ok: true, output: '' },
  ]
  lead = [
    ...tool(1, 'Bash', 'Read the start and the end of notes.md', { command: `head -c 600 ${A}/notes.md; tail -c 900 ${A}/notes.md` }),
    ...tool(2, 'Read', 'Read pipeline/check.py (lines 10–30)', { file_path: `${A}/pipeline/check.py`, offset: '10', limit: '20' }),
  ]
  await open(page)
  const steps = page.locator('.task-panel .feed-tool summary')
  await expect(steps).toHaveCount(2)
  await expect(steps.nth(0)).toHaveText('Read the start and the end of notes.md')
  await expect(steps.nth(1)).toHaveText('Read pipeline/check.py (lines 10–30)')
  const raw = page.locator('.task-panel .feed-tool .tool-raw')
  await expect(raw.nth(0)).toBeHidden()
  await steps.nth(0).click()
  await expect(raw.nth(0)).toBeVisible()
  await expect(raw.nth(0)).toHaveText(`head -c 600 ${A}/notes.md; tail -c 900 ${A}/notes.md`)
  // A call without a command shows its input, a name: value line each.
  await steps.nth(1).click()
  await expect(raw.nth(1)).toContainText(`file_path: ${A}/pipeline/check.py`)
})

test('a file the summary names opens in the Files tab, and the URL says so', async ({ page }) => {
  lead = [{
    type: 'result', taskId: 'task-a', seq: 0.5, ts: now, ok: true, durationMs: 1, turns: 3, costUsd: 0.1,
    summary: 'Wrote `report.md` and pipeline/check.py; `gone.py` was removed.',
    links: { 'report.md': 'alpha/widget/report.md', 'pipeline/check.py': 'alpha/widget/pipeline/check.py' },
  }]
  await open(page)
  await expect(page).toHaveURL(/[?&]task=task-a(&|$)/)
  await expect(page).toHaveURL(/[?&]tab=activity(&|$)/)
  const result = page.locator('.task-panel .feed-result')
  await expect(result.locator('a.file-link')).toHaveCount(2)
  // Only what the server found: a file that is gone stays text.
  await expect(result.locator('a.file-link', { hasText: 'gone.py' })).toHaveCount(0)
  await expect(result.locator('a.file-link').first()).toHaveAttribute('href', /tab=files&file=alpha\/widget\/report\.md/)
  await result.locator('a.file-link', { hasText: 'pipeline/check.py' }).click()
  // The file opens in the viewer (which takes the panel's column), the task on its Files tab.
  await expect(page.locator('.viewer')).toBeVisible()
  await expect(page).toHaveURL(/[?&]tab=files(&|$)/)
  await expect(page).toHaveURL(/[?&]file=alpha\/widget\/pipeline\/check\.py(&|$)/)
  // Back returns to the activity, the file closed.
  await page.goBack()
  await expect(page).toHaveURL(/[?&]tab=activity(&|$)/)
  await expect(page).not.toHaveURL(/[?&]file=/)
  await expect(page.locator('.task-panel').getByRole('button', { name: 'Activity' })).toHaveClass(/on/)
})

test('a link with a task, its tab and a file opens all three', async ({ page }) => {
  await page.route('**/api/**', (route) => {
    const p = new URL(route.request().url()).pathname
    if (p === '/api/events') return route.fulfill({ status: 200, contentType: 'text/event-stream', body: '' })
    if (p === '/api/tasks/task-a/events') return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ taskId: 'task-a', events }) })
    return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(answer(p, new URL(route.request().url()).searchParams.get('path'))) })
  })
  await page.goto('/?project=alpha&thread=t1&task=task-a&tab=files&file=alpha/widget/report.md')
  await expect(page.locator('.viewer')).toBeVisible()
  await expect(page).toHaveURL(/[?&]file=alpha\/widget\/report\.md(&|$)/)
  // Under the file: the task, on its Files tab.
  await page.locator('.viewer').getByRole('button', { name: 'Back' }).click()
  await expect(page.locator('.task-panel')).toBeVisible()
  await expect(page.locator('.task-panel').getByRole('button', { name: /^Files/ })).toHaveClass(/on/)
  await expect(page).toHaveURL(/[?&]task=task-a&tab=files(&|$)/)
  await expect(page).not.toHaveURL(/[?&]file=/)
})

test('Stop is red and asks before it stops the task', async ({ page }) => {
  patch = { state: 'running', activity: 'Write the widget' }
  const cancels: string[] = []
  page.on('request', (r) => { if (r.method() === 'POST' && r.url().endsWith('/cancel')) cancels.push(new URL(r.url()).pathname) })
  await open(page)
  const stop = page.locator('.task-panel .panel-meta').getByRole('button', { name: 'Stop' })
  await expect(stop).toHaveCSS('background-color', 'rgb(220, 38, 38)')
  const dialog = page.getByRole('dialog', { name: 'Stop this task?' })
  // Cancel, and Escape, leave it running.
  await stop.click()
  await expect(dialog).toContainText('Build the widget')
  await dialog.getByRole('button', { name: 'Cancel' }).click()
  await expect(dialog).toBeHidden()
  await stop.click()
  await page.keyboard.press('Escape')
  await expect(dialog).toBeHidden()
  expect(cancels).toEqual([])
  // Only the dialog's Stop task stops it.
  await stop.click()
  await dialog.getByRole('button', { name: 'Stop task' }).click()
  await expect(dialog).toBeHidden()
  await expect.poll(() => cancels).toEqual(['/api/tasks/task-a/cancel'])
})

for (const size of [{ width: 1280, height: 800 }, { width: 390, height: 844 }]) {
  test(`a long activity line is cut to fit with … (${size.width}px)`, async ({ page }) => {
    await page.setViewportSize(size)
    patch = { state: 'running', activity: 'Message story-history-founding: ' + 'the operator asked to play every story and make it better, '.repeat(8) }
    await open(page)
    const line = page.locator('.task-panel .panel-activity')
    await expect(line).toBeVisible()
    // Once the pane has slid in.
    await line.evaluate((el) => Promise.all(el.closest('.task-panel')!.getAnimations().map((a) => a.finished)))
    const m = await line.evaluate((el) => {
      const panel = el.closest('.task-panel')!
      const p = panel.getBoundingClientRect()
      const r = el.getBoundingClientRect()
      return { overflow: getComputedStyle(el).textOverflow, cut: el.scrollWidth > el.clientWidth,
        inside: r.right <= p.right + 0.5, panelFits: panel.scrollWidth <= panel.clientWidth, viewport: p.right <= innerWidth + 0.5 }
    })
    expect(m).toEqual({ overflow: 'ellipsis', cut: true, inside: true, panelFits: true, viewport: true })
  })
}

// The header is always three lines: state and activity; stats; model, attempt and buttons.
const rowTops = (page: Page) => page.locator('.task-panel .panel-meta > .meta-row').evaluateAll((rows) =>
  rows.map((r) => { const b = r.getBoundingClientRect(); return { top: b.top, bottom: b.bottom, height: b.height } }))
const states: Record<string, Record<string, unknown>> = {
  running: { state: 'running', activity: 'Write the widget', model: 'claude-opus-5-5', attempt: 2 },
  queued: { state: 'queued', costUsd: 0, turns: null, model: null, canRerun: false, canArchive: false },
  'failed, nothing to do': { state: 'failed', costUsd: 0, turns: null, model: null, canResume: false, canRerun: false },
  succeeded: { state: 'succeeded' },
}
for (const width of [1920, 1280, 390]) {
  for (const [name, p] of Object.entries(states)) {
    test(`the header stays three lines: ${name} at ${width}px`, async ({ page }) => {
      await page.setViewportSize({ width, height: 900 })
      patch = p
      await open(page)
      await expect(page.locator('.task-panel .panel-activity')).toBeVisible()
      const rows = await rowTops(page)
      expect(rows).toHaveLength(3)
      for (const r of rows) expect(r.height).toBeGreaterThanOrEqual(24)
      expect(rows[1].top).toBeGreaterThanOrEqual(rows[0].bottom)
      expect(rows[2].top).toBeGreaterThanOrEqual(rows[1].bottom)
    })
  }
}

// Before the model's name, its maker's logo, the machine button's height.
for (const [model, maker] of [
  ['claude-opus-5-5', 'Anthropic'], ['oc:local/splash-qwen4-35b-a3b-q8', 'Qwen (Alibaba)'],
  ['agy:gemini-4-carbon-medium', 'Google'], ['oc:local/nemotron-3-nano-omni', 'NVIDIA'], ['mystery-1', null],
] as const) {
  test(`the model's maker logo: ${model}`, async ({ page }) => {
    patch = { state: 'running', model }
    await open(page)
    const row = page.locator('.task-panel .panel-actions')
    await expect(row).toContainText(model.replace('claude-', ''))
    const logo = row.locator('img.model-logo')
    if (!maker) return expect(logo).toHaveCount(0)
    await expect(logo).toHaveAttribute('alt', maker)
    // Loaded, it comes right before the name, and is 24px like the 📊 button.
    await expect.poll(() => logo.evaluate((img: HTMLImageElement) => img.complete && img.naturalWidth > 0)).toBe(true)
    expect(await logo.evaluate((el) => el.nextElementSibling?.textContent)).toBe(model.replace('claude-', ''))
    const box = await logo.boundingBox()
    expect([box?.width, box?.height]).toEqual([24, 24])
  })
}
