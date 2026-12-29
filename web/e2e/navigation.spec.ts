// Navigation history (web/src/navigation.ts): every pane the reader opens is
// a step that back walks through, in order, whether it is the browser's back
// or a pane's ‹. Runs the UI from the Vite dev server with the API answered
// in the browser from fixtures, so it needs no sign-in and touches nothing.
//
//   npx playwright test --config web/playwright.config.ts
import { expect, test, type Page } from '@playwright/test'

const now = 1_760_000_000
const project = (slug: string, name: string) => ({ slug, name, description: '', createdAt: now, updatedAt: now, threads: 2, tasks: 1 })
const thread = (id: string, title: string, proj: string, taskIds: string[] = []) => ({
  id, title, project: proj, kind: 'chat', createdAt: now, updatedAt: now, messageCount: 1, taskIds,
})
const task = {
  id: 'task-a', threadId: 't1', title: 'Build the widget', slug: 'widget', problem: 'Make it.', state: 'succeeded',
  activity: null, createdAt: now, startedAt: now, finishedAt: now, error: null, costUsd: 0.1, turns: 3,
  outputDir: 'alpha/widget', artifacts: [], pending: [], attempt: 1, parentId: null, sessionId: null, resumedFrom: null,
  outputSlug: 'widget', project: 'alpha', model: null, costIsEstimate: false, canResume: false, canRerun: true,
  canRestart: false, canPause: false, canContinue: false, canArchive: true,
}
const THREADS: Record<string, ReturnType<typeof thread>[]> = {
  alpha: [thread('t1', 'Widgets', 'alpha', ['task-a']), thread('t2', 'Ideas', 'alpha')],
  beta: [thread('t3', 'Beta talk', 'beta')],
}
const messages: Record<string, unknown[]> = {
  t1: [{ id: 'm1', role: 'dex', kind: 'tasks', text: 'Started 1 task', data: { tasks: [task] }, ts: now }],
  t2: [{ id: 'm2', role: 'user', kind: 'text', text: 'An idea', data: {}, ts: now }],
  t3: [{ id: 'm3', role: 'user', kind: 'text', text: 'Hello beta', data: {}, ts: now }],
}

/** The task graph's nodes (none unless a test sets them). */
let dag: unknown[] = []
let dagEdges: unknown[] = []
/** The task task-a started (its Subtasks tab), and the windows the graph asked for. */
const child = { ...task, id: 'task-b', title: 'Paint the widget', slug: 'paint', state: 'failed', threadId: 't1' }
let dagAsked: URLSearchParams[] = []
/** task-a's family: the task that started it, the one it started, and that one's second attempt. */
const fnode = (id: string, title: string, state: string, attempt = 1) =>
  ({ kind: 'task', id, chain: id, title, state, attempt, threadId: 't1', threadTitle: 'Widgets', createdAt: now, finishedAt: null })
const family = {
  nodes: [fnode('task-p', 'Plan the widgets', 'succeeded'), fnode('task-a', 'Build the widget', 'succeeded'),
    fnode('task-b', 'Paint the widget', 'failed'), fnode('task-b2', 'Paint the widget', 'running', 2)],
  edges: [{ from: 'task-p', to: 'task-a', kind: 'started' }, { from: 'task-a', to: 'task-b', kind: 'started' },
    { from: 'task-b', to: 'task-b2', kind: 'attempt' }],
}
/** Someone signed in who may manage users, which shows Skills and Users. */
let admin = false

function answer(url: URL): unknown {
  const p = url.pathname
  const q = url.searchParams
  if (p === '/api/auth/me') {
    if (!admin) return { state: 'open', user: null, googleEnabled: false, passwordEnabled: false }
    return { state: 'ok', googleEnabled: false, passwordEnabled: true, user: {
      id: 'u1', email: 'a@b.c', name: 'A', picture: null, role: 'admin', projects: [], username: 'a', isAdmin: true,
      authorised: true, capabilities: ['manage_users', 'manage_projects', 'run_tasks', 'design', 'view'], mustChangePassword: false, createdAt: now } }
  }
  if (p === '/api/auth/users') return { users: [] }
  if (p === '/api/ideas') return { log: null, ideas: [] }
  if (p === '/api/costs') return { totals: { day: 0, week: 0, month: 0, all_time: 0 }, series: [], coverage: { spend: 0, with_tokens: 0, inferred: 0 },
    period: q.get('period'), granularity: q.get('granularity'), group: q.get('group'), offset: 0, earliest: null, projects: ['alpha'] }
  if (p === '/api/skills') return { skills: [], projects: [] }
  if (p === '/api/health') return { ok: true, workspace: '', assetsDir: '', model: 'test', concurrency: 1, manim: true, autoApprove: false, authenticated: true, running: 0, queued: 0 }
  if (p === '/api/settings') return { settings: { auto_approve: false }, costs: { day: 0, week: 0, month: 0, all_time: 0 } }
  if (p === '/api/tasks') return { tasks: [task] }
  if (p === '/api/tasks/task-a') return { task }
  if (p === '/api/tasks/task-a/events') return { taskId: 'task-a', events: [] }
  if (p === '/api/tasks/task-a/messages') return { messages: [] }
  if (/^\/api\/tasks\/task-[ab]\/family$/.test(p)) return { taskId: p.split('/')[3], ...family }
  if (p === '/api/tasks/task-b') return { task: child }
  if (p === '/api/tasks/task-b/events') return { taskId: 'task-b', events: [], more: false }
  if (p === '/api/tasks/task-b/messages') return { messages: [] }
  if (p === '/api/projects') return { projects: [project('alpha', 'Alpha'), project('beta', 'Beta')], default: 'alpha' }
  if (p === '/api/threads') return { threads: THREADS[q.get('project') ?? 'alpha'] ?? [] }
  const t = /^\/api\/threads\/(t\d)$/.exec(p)
  if (t) {
    const summary = Object.values(THREADS).flat().find((x) => x.id === t[1])!
    return { thread: { ...summary, messages: messages[t[1]] }, tasks: t[1] === 't1' ? [task] : [] }
  }
  if (p === '/api/packages') return { packages: admin ? [{ slug: 'widget', displayName: 'Widget', files: 1, path: 'alpha/widget', tags: [], taskId: null, lastActivity: null }] : [] }
  if (p === '/api/feed') return { project: 'alpha', projects: ['alpha'], topics: [] }
  if (p === '/api/dag') {
    dagAsked.push(q)
    return { project: 'alpha', nodes: dag, edges: dagEdges }
  }
  if (p === '/api/kg') {
    const entity = (id: string, title: string, type: string) => ({
      kind: 'entity', id, chain: id, slug: '', package: '', title,
      entityType: type, aliases: [], description: null, createdAt: now,
      createdBy: 'dex', updatedAt: null, updatedBy: null, attempt: 1, activity: null,
      threadId: null, threadTitle: null, costUsd: null, finishedAt: null,
    })
    return {
      project: q.get('project'),
      nodes: [entity('1', 'Rome', 'civilization'), entity('2', 'Augustus', 'figure')],
      edges: [{ from: '1', to: '2', kind: 'relation', id: '1', relation: 'ruled', confidence: 0.9, note: null, createdAt: now, createdBy: 'dex' }],
    }
  }
  if (/^\/api\/projects\/[^/]+\/skills$/.test(p)) return { skills: [] }
  if (/\/guide$/.test(p)) return { project: project('alpha', 'Alpha'), path: 'AGENTS.md', text: '# Alpha guide' }
  if (p === '/api/assets') {
    const path = q.get('path') ?? ''
    if (q.get('match')) {
      return { kind: 'dir', path, entries: ['notes.md', 'readme.md'].map((n) => ({ name: `${path}/${n}`, dir: false, kind: 'markdown', bytes: 10 })) }
    }
    return { kind: 'file', path, ext: 'md', content: `# ${path}` }
  }
  return { ok: true }
}

async function open(page: Page) {
  await page.route('**/api/**', async (route) => {
    const url = new URL(route.request().url())
    // The live stream: nothing happens while the test runs.
    if (url.pathname === '/api/events') return route.fulfill({ status: 200, contentType: 'text/event-stream', body: '' })
    return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(answer(url)) })
  })
  await page.goto('/?project=alpha&thread=t1')
  await expect(thread_(page)).toHaveText('Widgets')
}

const thread_ = (page: Page) => page.locator('.thread-row.on .thread-title')

/** What is on screen: the thread, the task panel, the viewer's file, and which full pane is open. */
async function where(page: Page) {
  const dialog = page.locator('section.viewer[role="dialog"]')
  return {
    thread: (await thread_(page).textContent())?.trim() ?? null,
    task: (await page.locator('.task-panel .panel-name').count()) ? (await page.locator('.task-panel .panel-name').textContent())?.trim() : null,
    // A file's viewer is labelled with its path: its name is enough here.
    pane: (await dialog.count()) ? ((await dialog.first().getAttribute('aria-label')) ?? '').split('/').pop() : null,
    view: await page.locator('.side-menu .menu-item.on .menu-label').first().textContent(),
  }
}

const at = async (page: Page, expected: Partial<Awaited<ReturnType<typeof where>>>) => {
  await expect.poll(async () => {
    const w = await where(page)
    return Object.fromEntries(Object.keys(expected).map((k) => [k, w[k as keyof typeof w]]))
  }).toEqual(expected)
}

test('back walks through every pane that led here, in order, and forward again', async ({ page }) => {
  await open(page)
  const places = []
  const step = async (act: () => Promise<unknown>, expected: Parameters<typeof at>[1]) => {
    await act()
    await at(page, expected)
    places.push(expected)
  }
  places.push({ thread: 'Widgets', task: null, pane: null })
  await step(() => page.locator('.thread-open', { hasText: 'Ideas' }).click(), { thread: 'Ideas', task: null, pane: null })
  await step(() => page.locator('.thread-open', { hasText: 'Widgets' }).click(), { thread: 'Widgets', task: null, pane: null })
  await step(() => page.locator('.task-chip', { hasText: 'Build the widget' }).first().click(), { thread: 'Widgets', task: 'Build the widget', pane: null })
  await page.getByRole('button', { name: /^Files/ }).click()
  await step(() => page.locator('.asset-row', { hasText: 'notes.md' }).click(), { task: 'Build the widget', pane: 'notes.md' })
  // The pane's ‹ is a step back, so the file it leaves is no longer behind us.
  await page.locator('section.viewer .back-btn').click()
  await at(page, { task: 'Build the widget', pane: null })
  places.pop()
  await step(() => page.locator('.asset-row', { hasText: 'readme.md' }).click(), { task: 'Build the widget', pane: 'readme.md' })
  await step(() => page.getByRole('button', { name: 'Task graph', exact: true }).click(), { view: 'Task graph', task: 'Build the widget', pane: 'readme.md' })
  await step(() => page.getByRole('button', { name: 'Chat', exact: true }).click(), { view: 'Chat', task: 'Build the widget', pane: 'readme.md' })
  await step(() => page.getByRole('button', { name: /^Guide/ }).click(), { pane: 'Project instructions' })

  // Back, one step at a time: the browser's button.
  for (let i = places.length - 2; i >= 0; i--) {
    await page.goBack()
    await at(page, places[i])
  }
  // Forward again, all the way.
  for (let i = 1; i < places.length; i++) {
    await page.goForward()
    await at(page, places[i])
  }
})

test("on a wide screen too, each pane's ‹ steps back through what led to it", async ({ page }) => {
  await open(page)
  await page.locator('.thread-open', { hasText: 'Ideas' }).click()
  await page.locator('.thread-open', { hasText: 'Widgets' }).click()
  await page.locator('.task-chip', { hasText: 'Build the widget' }).first().click()
  await page.getByRole('button', { name: /^Files/ }).click()
  await page.locator('.asset-row', { hasText: 'notes.md' }).click()
  await page.getByRole('button', { name: 'Task graph', exact: true }).click()
  await page.getByRole('button', { name: /^Guide/ }).click()
  await at(page, { pane: 'Project instructions' })
  const backIn = (pane: string) => page.locator(`section[aria-label="${pane}"] .back-btn, section[aria-label$="${pane}"] .back-btn`).first()
  await expect(backIn('Project instructions')).toBeVisible()
  await backIn('Project instructions').click()
  await at(page, { view: 'Task graph', pane: 'notes.md' })
  // The graph is a view, not a pane: the browser's back leaves it.
  await page.goBack()
  await at(page, { view: 'Chat', task: 'Build the widget', pane: 'notes.md' })
  await backIn('notes.md').click()
  await at(page, { task: 'Build the widget', pane: null })
  await expect(page.locator('.task-panel .back-btn')).toBeVisible()
  await page.locator('.task-panel .back-btn').click()
  await at(page, { thread: 'Widgets', task: null, pane: null })
  // The browser's back carries on from there: the thread before.
  await page.goBack()
  await at(page, { thread: 'Ideas' })
})

test('the task graph is a main view; a task clicked in it opens beside it', async ({ page }) => {
  dag = [{ id: 'task-a', title: 'Build the widget', state: 'succeeded', attempt: 1, threadId: 't1', threadTitle: 'Widgets', createdAt: now, finishedAt: now }]
  try {
    await open(page)
    await page.locator('.thread-open', { hasText: 'Ideas' }).click()
    await page.getByRole('button', { name: 'Task graph', exact: true }).click()
    await expect(page).toHaveURL(/view=graph/)
    await page.locator('.graph-node').first().click()
    await at(page, { view: 'Task graph', thread: 'Widgets', task: 'Build the widget', pane: null })
    await expect(page.locator('section.task-graph')).toBeVisible()
    await expect(page.locator('.graph-node.open')).toHaveCount(1)
    await page.goBack()
    await at(page, { view: 'Task graph', thread: 'Ideas', task: null })
  } finally {
    dag = []
  }
})

// On a phone the panes stack, and ‹ is the way out of each.
test.describe('on a phone', () => {
  test.use({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true })

test("a pane's ‹ goes back a step, not out of everything", async ({ page }) => {
  await open(page)
  await page.locator('.task-chip', { hasText: 'Build the widget' }).first().click()
  await page.getByRole('button', { name: /^Files/ }).click()
  await page.locator('.asset-row', { hasText: 'notes.md' }).click()
  await page.locator('section.viewer .back-btn').click()
  await page.locator('.asset-row', { hasText: 'readme.md' }).click()
  await at(page, { task: 'Build the widget', pane: 'readme.md' })
  // The viewer's ‹: where it was opened from (the task, the viewer closed)…
  await page.locator('section.viewer .back-btn').click()
  await at(page, { task: 'Build the widget', pane: null })
  // …and the browser's forward undoes that step.
  await page.goForward()
  await at(page, { task: 'Build the widget', pane: 'readme.md' })
  await page.locator('section.viewer .back-btn').click()
  await at(page, { task: 'Build the widget', pane: null })
  // The task panel's ‹: the thread as it was before the task opened.
  await page.locator('.task-panel .back-btn').click()
  await at(page, { thread: 'Widgets', task: null, pane: null })
})
})

test('views, projects and closing a pane are steps too; the first page is not left by ‹', async ({ page }) => {
  await open(page)
  await page.getByRole('button', { name: 'Review feed', exact: true }).click()
  await at(page, { view: 'Review feed' })
  await page.goBack()
  await at(page, { view: 'Chat', thread: 'Widgets' })
  // A pane opened on the first page: its ‹ closes it rather than leaving dex.
  await page.goto('/?project=alpha&thread=t1')
  await at(page, { thread: 'Widgets' })
  await page.locator('.task-chip', { hasText: 'Build the widget' }).first().click()
  await at(page, { task: 'Build the widget' })
  await page.locator('.task-panel .back-btn').click()
  await at(page, { task: null })
  await page.goForward()
  await at(page, { task: 'Build the widget' })
  await page.reload()
  // A reload keeps the open panes.
  await at(page, { thread: 'Widgets', task: 'Build the widget' })
})

// Every pane a phone can have open, then every way out of it in the side menu.
// On a phone a pane covers the page, so each must end up showing what was picked.
test.describe('on a phone, the side menu always gets you there', () => {
  test.use({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true })
  test.beforeEach(() => { admin = true })
  test.afterEach(() => { admin = false })

  const menu = (page: Page) => page.getByRole('button', { name: /^Menu/ }).click()
  const item = (page: Page, name: string) => page.locator('.side-menu .menu-item').filter({ hasText: new RegExp(`${name}$`) }).click()
  const task = (page: Page) => page.locator('.task-chip', { hasText: 'Build the widget' }).first().click()

  const panes: Record<string, { open: (page: Page) => Promise<unknown>; shown: string }> = {
    task: { open: task, shown: '.task-panel' },
    file: {
      open: async (page) => {
        await task(page)
        await page.getByRole('button', { name: /^Files/ }).click()
        await page.locator('.asset-row', { hasText: 'notes.md' }).click()
      },
      shown: 'section.viewer',
    },
    guide: { open: async (page) => { await menu(page); await item(page, 'Guide') }, shown: '[aria-label="Project instructions"]' },
    costs: { open: async (page) => { await menu(page); await item(page, 'Cost dashboard') }, shown: '[aria-label="Cost dashboard"]' },
    skills: { open: async (page) => { await menu(page); await item(page, 'Skills') }, shown: 'section.viewer[aria-label="Skills"]' },
    users: { open: async (page) => { await menu(page); await item(page, 'Users and access') }, shown: '[aria-label="Users and access"]' },
  }

  const targets: Record<string, { go: (page: Page) => Promise<unknown>; shown: string }> = {
    Home: { go: (page) => item(page, 'Home'), shown: '.home-card' },
    Library: { go: (page) => item(page, 'Library'), shown: '.library' },
    'Task graph': { go: (page) => item(page, 'Task graph'), shown: 'section.task-graph' },
    'Knowledge graph': { go: (page) => item(page, 'Knowledge graph'), shown: 'section.kg-view' },
    'Review feed': { go: (page) => item(page, 'Review feed'), shown: '.review-feed' },
    Guide: { go: (page) => item(page, 'Guide'), shown: '[aria-label="Project instructions"]' },
    'Cost dashboard': { go: (page) => item(page, 'Cost dashboard'), shown: '[aria-label="Cost dashboard"]' },
    Skills: { go: (page) => item(page, 'Skills'), shown: 'section.viewer[aria-label="Skills"]' },
    'Users and access': { go: (page) => item(page, 'Users and access'), shown: '[aria-label="Users and access"]' },
    thread: { go: (page) => page.locator('.thread-open', { hasText: 'Ideas' }).click(), shown: '.composer' },
    Chat: { go: (page) => page.locator('.menu-item', { hasText: 'Chat' }).click(), shown: '.composer' },
  }

  for (const [from, pane] of Object.entries(panes)) {
    for (const [to, target] of Object.entries(targets)) {
      test(`from ${from} to ${to}`, async ({ page }) => {
        await open(page)
        await pane.open(page)
        await expect(page.locator(pane.shown).first()).toBeVisible()
        await menu(page)
        await target.go(page)
        if (to === 'Chat') await menu(page)
        await expect(page.locator('.threads')).not.toBeInViewport()
        const shown = page.locator(target.shown).first()
        await expect(shown).toBeVisible()
        // It is on top: nothing left open is covering it.
        const box = (await shown.boundingBox())!
        const hit = await page.evaluate(([x, y, sel]) =>
          !!document.elementFromPoint(x, y)?.closest(sel), [box.x + box.width / 2, box.y + box.height / 2, target.shown] as const)
        expect(hit).toBe(true)
      })
    }
  }

  test('going back returns to the pane that was left', async ({ page }) => {
    await open(page)
    await task(page)
    await menu(page)
    await item(page, 'Library')
    await expect(page.locator('.task-panel')).toHaveCount(0)
    await page.goBack()
    await expect(page.locator('.task-panel')).toBeVisible()
  })
})

test('the same view leaves a pane open beside it on a wide screen', async ({ page }) => {
  await open(page)
  await page.locator('.task-chip', { hasText: 'Build the widget' }).first().click()
  await page.locator('.side-menu').getByRole('button', { name: 'Task graph', exact: true }).click()
  await expect(page.locator('.task-panel')).toBeVisible()
})

test('other work posted in a task activity goes straight to its thread', async ({ page }) => {
  await open(page)
  await page.route('**/api/tasks/task-a/messages', (route) => route.request().method() === 'POST'
    ? route.fulfill({ json: { message: null, routed: { intent: 'task', threadId: 't2', threadTitle: 'Ideas', reason: '' } } })
    : route.fulfill({ json: { messages: [] } }))
  await page.locator('.task-chip', { hasText: 'Build the widget' }).first().click()
  const note = page.getByPlaceholder('Ask for a change…')
  await note.fill('Something else entirely')
  await note.press('Enter')
  await expect(page.locator('.task-panel')).toHaveCount(0)
  await expect(thread_(page)).toHaveText('Ideas')
})


test('the task graph narrows to any number of statuses', async ({ page }) => {
  const node = (id: string, title: string, state: string, kind?: string) =>
    ({ id, title, state, kind, attempt: 1, threadId: 't1', threadTitle: 'Widgets', createdAt: now, finishedAt: null })
  dag = [
    node('r', 'The request', 'running', 'request'),
    node('a', 'Running one', 'running'), node('b', 'Failed one', 'failed'), node('c', 'Queued one', 'queued'),
  ]
  dagEdges = [{ from: 'r', to: 'a', kind: 'planned' }, { from: 'r', to: 'b', kind: 'planned' }]
  await open(page)
  await page.getByRole('button', { name: 'Task graph', exact: true }).click()
  const nodes = page.locator('.graph-node')
  await expect(nodes).toHaveCount(4)
  const filter = page.locator('.task-graph-filters summary')
  await expect(filter).toHaveText('All statuses')
  await filter.click()
  await page.getByRole('checkbox', { name: /failed/ }).check()
  await expect(filter).toHaveText('failed')
  await expect(nodes).toHaveCount(2)
  await expect(page.locator('.task-graph-canvas')).toContainText('The request')
  await expect(page.locator('.task-graph-canvas')).not.toContainText('Running one')
  await page.getByRole('checkbox', { name: /queued/ }).check()
  await expect(filter).toHaveText('2 statuses')
  await expect(nodes).toHaveCount(3)
  await page.getByRole('button', { name: 'All statuses' }).click()
  await expect(nodes).toHaveCount(4)
  dag = []
  dagEdges = []
})

test('more than ten tasks from one request are a block with one arrow', async ({ page }) => {
  const node = (id: string, state: string, kind?: string) =>
    ({ id, title: id, state, kind, attempt: 1, threadId: 't1', threadTitle: 'Widgets', createdAt: now, finishedAt: null })
  const ids = Array.from({ length: 12 }, (_, k) => `task-${k}`)
  dag = [node('r', 'running', 'request'), ...ids.map((id) => node(id, 'queued'))]
  dagEdges = ids.map((to) => ({ from: 'r', to, kind: 'planned' }))
  try {
    await open(page)
    await page.getByRole('button', { name: 'Task graph', exact: true }).click()
    await expect(page.locator('.graph-node')).toHaveCount(13)
    await expect(page.locator('.task-graph-block')).toHaveCount(1)
    await expect(page.locator('.task-graph-board svg > path')).toHaveCount(1)
    const x = await page.locator('.graph-node.queued').evaluateAll((els) => els.map((e) => e.getBoundingClientRect().x))
    expect(new Set(x).size).toBe(2)
  } finally {
    dag = []
    dagEdges = []
  }
})

test('the Subtasks tab draws the whole family; a box opens that task on its Subtasks tab, and back returns', async ({ page }) => {
  await open(page)
  await page.locator('.task-chip', { hasText: 'Build the widget' }).first().click()
  await at(page, { task: 'Build the widget' })
  const tab = page.locator('.task-panel .tabs button.on')
  await expect(tab).toHaveText('Activity')
  await page.locator('.task-panel .tabs button', { hasText: 'Subtasks' }).click()
  await expect(tab).toHaveText('Subtasks (1)')
  const boxes = page.locator('.subtask-family .graph-node')
  // Every depth, up and down, and both of the child's attempts.
  await expect(boxes).toHaveCount(4)
  await expect(page.locator('.subtask-family .graph-node.open')).toContainText('Build the widget')
  await expect(page.locator('.subtask-family .task-graph-label', { hasText: 'next attempt' })).toHaveCount(1)
  await expect(page.locator('.subtask-family .task-graph-label', { hasText: 'started' })).toHaveCount(2)
  await page.locator('.subtask-family .graph-node', { hasText: 'Paint the widget' }).filter({ hasText: 'failed' }).click()
  await at(page, { task: 'Paint the widget' })
  await expect(tab).toHaveText('Subtasks')
  await expect(page.locator('.subtask-family .graph-node.open')).toContainText('failed')
  // Its other tabs are a click away, and back returns to the parent on its Subtasks tab.
  await page.locator('.task-panel .tabs button', { hasText: 'Activity' }).click()
  await expect(tab).toHaveText('Activity')
  await page.locator('.task-panel .back-btn').click()
  await at(page, { task: 'Build the widget' })
  await expect(tab).toHaveText('Subtasks (1)')
  await page.goForward()
  await at(page, { task: 'Paint the widget' })
  await page.goBack()
  await at(page, { task: 'Build the widget' })
  await expect(tab).toHaveText('Subtasks (1)')
})

test('the Subtasks tab pauses the task and its subtasks only while something runs, and resumes only what is paused', async ({ page }) => {
  await open(page)
  const counts = (active: number, paused: number) => ({ tasks: 4, active, paused, canPause: active > 0, canResume: paused > 0 })
  let subtree = counts(1, 0)
  const asked: string[] = []
  await page.route(/\/api\/tasks\/task-a\/(family|subtree)$/, async (route) => {
    const req = route.request()
    if (req.url().endsWith('/subtree')) {
      const action = (req.postDataJSON() as { action: 'pause' | 'resume' }).action
      asked.push(action)
      subtree = action === 'pause' ? counts(0, 1) : counts(1, 0)
      return route.fulfill({ json: { action, changed: ['task-b2'], subtree } })
    }
    return route.fulfill({ json: { taskId: 'task-a', ...family, subtree } })
  })
  await page.locator('.task-chip', { hasText: 'Build the widget' }).first().click()
  await page.locator('.task-panel .tabs button', { hasText: 'Subtasks' }).click()
  const pause = page.locator('.subtree-controls button', { hasText: 'Pause' })
  const resume = page.locator('.subtree-controls button', { hasText: 'Resume' })
  // One subtask is running: it can be paused, and nothing is paused to resume.
  await expect(pause).toBeEnabled()
  await expect(pause).toHaveText('Pause all (1)')
  await expect(resume).toBeDisabled()
  await pause.click()
  await expect(resume).toBeEnabled()
  await expect(resume).toHaveText('Resume all (1)')
  await expect(pause).toBeDisabled()
  await resume.click()
  await expect(pause).toBeEnabled()
  await expect(resume).toBeDisabled()
  expect(asked).toEqual(['pause', 'resume'])
})

test('the ✕ beside the bell closes every side pane at once, as one step', async ({ page }) => {
  await open(page)
  await expect(page.locator('.close-sides')).toHaveCount(0)
  await page.locator('.task-chip', { hasText: 'Build the widget' }).first().click()
  await page.locator('.task-panel .tabs button', { hasText: 'Files' }).click()
  await page.locator('.asset-row', { hasText: 'notes.md' }).click()
  await at(page, { task: 'Build the widget', pane: 'notes.md' })
  await page.locator('.close-sides').click()
  await at(page, { thread: 'Widgets', task: null, pane: null })
  await expect(page.locator('.close-sides')).toHaveCount(0)
  await page.goBack()
  await at(page, { task: 'Build the widget', pane: 'notes.md' })
})

test('the graph shows a day at a time, and the arrows step a day back and forward', async ({ page }) => {
  dagAsked = []
  await open(page)
  await page.getByRole('button', { name: 'Task graph', exact: true }).click()
  const day = page.locator('.graph-day')
  await expect(day).toHaveText('Last 24 hours')
  await expect.poll(() => dagAsked.length).toBeGreaterThan(0)
  const window = (q: URLSearchParams) => [Number(q.get('since')), Number(q.get('until'))]
  const [since, until] = window(dagAsked[dagAsked.length - 1])
  expect(until - since).toBe(86400)
  expect(Math.abs(until - Date.now() / 1000)).toBeLessThan(120)
  const after = page.getByRole('button', { name: 'The day after' })
  await expect(after).toBeDisabled()
  await page.getByRole('button', { name: 'The day before' }).click()
  await expect(day).toHaveText('24–48 hours ago')
  await expect.poll(() => window(dagAsked[dagAsked.length - 1])[1]).toBeLessThan(until - 86000)
  await page.getByRole('button', { name: 'The day before' }).click()
  await expect(page.getByRole('button', { name: 'Today' })).toBeVisible()
  await after.click()
  await after.click()
  await expect(day).toHaveText('Last 24 hours')
  await expect(after).toBeDisabled()
})
