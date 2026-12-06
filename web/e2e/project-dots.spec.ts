// The project picker's dots (web/src/components/ProjectPicker.tsx): green for a
// project with a task running now, grey for the rest. "Running" comes from the
// server's count (/api/projects `running`) and from the tasks the page holds.
// API answered in the browser from fixtures, as in the other specs.
//
//   npx playwright test --config web/playwright.config.ts
import { expect, test, type Page } from '@playwright/test'

const now = 1_760_000_000
const task = {
  id: 'task-a', threadId: 't1', title: 'Build the widget', slug: 'widget', problem: 'Make it.', state: 'running',
  activity: null, createdAt: now, startedAt: now, finishedAt: null, error: null, costUsd: 0.1, turns: 3,
  outputDir: 'alpha/widget', artifacts: [], pending: [], attempt: 1, parentId: null, sessionId: null, resumedFrom: null,
  outputSlug: 'widget', project: 'alpha', model: null, costIsEstimate: false, canResume: false, canRerun: false,
  canRestart: false, canPause: true, canContinue: false, canArchive: false,
}
const thread = {
  id: 't1', title: 'Widgets', project: 'alpha', kind: 'chat', createdAt: now, updatedAt: now, messageCount: 1, taskIds: ['task-a'],
}
const project = (slug: string, name: string, running: number) =>
  ({ slug, name, description: '', createdAt: now, updatedAt: now, threads: 1, tasks: 1, running })

function answer(url: URL): unknown {
  const p = url.pathname
  if (p === '/api/auth/me') return { state: 'open', user: null, googleEnabled: false, passwordEnabled: false }
  if (p === '/api/health') return { ok: true, workspace: '', assetsDir: '', model: 'test', concurrency: 1, manim: true, autoApprove: false, authenticated: true, running: 1, queued: 0 }
  if (p === '/api/settings') return { settings: { auto_approve: false }, costs: { day: 0, week: 0, month: 0, all_time: 0 } }
  if (p === '/api/tasks') return { tasks: [task] }
  // alpha's count says 0: its running task is known from the page's own tasks.
  // beta runs one the page does not hold; gamma runs nothing.
  if (p === '/api/projects') return { projects: [project('alpha', 'Alpha', 0), project('beta', 'Beta', 2), project('gamma', 'Gamma', 0)], default: 'alpha' }
  if (p === '/api/threads') return { threads: [thread] }
  if (p === '/api/threads/t1') return { thread: { ...thread, messages: [] }, tasks: [task] }
  return { ok: true }
}

async function open(page: Page) {
  await page.route('**/api/**', async (route) => {
    const url = new URL(route.request().url())
    if (url.pathname === '/api/events') return route.fulfill({ status: 200, contentType: 'text/event-stream', body: '' })
    return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(answer(url)) })
  })
  await page.goto('/?project=alpha&thread=t1')
  await expect(page.locator('.thread-row.on .thread-title')).toHaveText('Widgets')
}

test('each project shows a green dot while something runs in it, grey otherwise', async ({ page }) => {
  await open(page)
  await expect(page.locator('.project-trigger .run-dot')).toHaveClass(/\bon\b/)

  await page.locator('.project-trigger').click()
  const dot = (name: string) => page.locator('.project-row', { hasText: name }).locator('.run-dot')
  await expect(dot('Alpha')).toHaveAttribute('aria-label', 'Running')
  await expect(dot('Beta')).toHaveAttribute('aria-label', 'Running')
  await expect(dot('Gamma')).toHaveAttribute('aria-label', 'Nothing running')
  await expect(dot('Gamma')).not.toHaveClass(/\bon\b/)
  const colour = (name: string) => dot(name).evaluate((el) => getComputedStyle(el).backgroundColor)
  expect(await colour('Alpha')).toBe('rgb(74, 222, 128)')
  expect(await colour('Gamma')).not.toBe('rgb(74, 222, 128)')
})
