// The Knowledge graph view (web/src/components/KnowledgeGraph.tsx): the
// project's ontology — entities as boxes, relations as arrows — with its
// controls: a time period (only what was added in the window), a multi-select
// of the entity types, and a multi-select of the usernames that added edges.
// API answered in the browser from fixtures, as in the other specs.
//
//   npx playwright test --config web/playwright.config.ts
import { expect, test, type Page } from '@playwright/test'

// Fresh, so the period windows hold it; `old` sits outside the 24h and 7d
// windows and inside the 30d one.
const now = Math.floor(Date.now() / 1000)
const old = now - 10 * 24 * 3600

const entity = (id: string, title: string, type: string, createdAt = now, epoch = 'Ancient') => ({
  kind: 'entity', id, chain: id, slug: '', package: '', title,
  entityType: type, aliases: [], description: `about ${title}`, createdAt, epoch,
  createdBy: 'dex', updatedAt: null, updatedBy: null, attempt: 1, activity: null,
  threadId: null, threadTitle: null, costUsd: null, finishedAt: null,
})
const relation = (id: string, from: string, to: string, label: string, by: string,
                  createdAt = now, epoch = 'Ancient') =>
  ({ from, to, kind: 'relation', id, relation: label, confidence: 0.9, note: null,
     createdAt, epoch, createdBy: by })

// Crete and its arrow sit in the other epoch and outside the short windows,
// so the period and epoch controls each have something to take away.
const kg = {
  project: 'alpha',
  nodes: [entity('1', 'Rome', 'civilization'), entity('2', 'Augustus', 'figure'),
    entity('3', 'Carthage', 'civilization'), entity('4', 'Crete', 'civilization', old, 'Medieval')],
  edges: [relation('1', '1', '2', 'ruled', 'dex'), relation('2', '1', '3', 'fought', 'stefana'),
    relation('3', '3', '4', 'traded_with', 'patrick', old, 'Medieval')],
}

const thread = {
  id: 't1', title: 'Civilizations', project: 'alpha', kind: 'chat',
  createdAt: now, updatedAt: now, messageCount: 0, taskIds: [],
}

// What the fixture serves: a test empties the graph or makes the fetch fail.
let kgFixture: unknown = kg
let kgFails = false

test.beforeEach(() => {
  kgFixture = kg
  kgFails = false
})

function answer(url: URL): unknown {
  const p = url.pathname
  if (p === '/api/auth/me') return { state: 'open', user: null, googleEnabled: false, passwordEnabled: false }
  if (p === '/api/health') return { ok: true, workspace: '', assetsDir: '', model: 'test', concurrency: 1, manim: true, autoApprove: false, authenticated: true, running: 0, queued: 0 }
  if (p === '/api/settings') return { settings: { auto_approve: false }, costs: { day: 0, week: 0, month: 0, all_time: 0 } }
  if (p === '/api/projects') return { projects: [{ slug: 'alpha', name: 'Alpha', description: '', createdAt: now, updatedAt: now, threads: 1, tasks: 0 }], default: 'alpha' }
  if (p === '/api/threads') return { threads: [thread] }
  if (p === '/api/threads/t1') return { thread: { ...thread, messages: [] }, tasks: [] }
  if (p === '/api/tasks') return { tasks: [] }
  if (p === '/api/kg') return kgFixture
  return { ok: true }
}

async function open(page: Page) {
  await page.route('**/api/**', async (route) => {
    const url = new URL(route.request().url())
    if (url.pathname === '/api/events') return route.fulfill({ status: 200, contentType: 'text/event-stream', body: '' })
    if (url.pathname === '/api/kg' && kgFails) {
      return route.fulfill({ status: 500, contentType: 'application/json', body: JSON.stringify({ detail: 'boom' }) })
    }
    return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(answer(url)) })
  })
  await page.goto('/?project=alpha&thread=t1&view=kg')
  await expect(page.locator('section.kg-view')).toBeVisible()
}

const counts = (page: Page) => page.locator('section.kg-view > .task-graph-body > p.muted').first()

test('the graph draws its entities and relations', async ({ page }) => {
  await open(page)
  await expect(page.locator('.graph-node', { hasText: 'Rome' })).toBeVisible()
  await expect(page.locator('.graph-node', { hasText: 'Augustus' })).toBeVisible()
  await expect(page.locator('.task-graph-label', { hasText: 'ruled' })).toBeVisible()
  await expect(counts(page)).toHaveText('4 of 4 entities, 3 of 3 relations. Click an entity to read it beside the graph.')
  // The arrows run under the boxes, never over them: a relation crossing
  // the graph must not bury an entity's text.
  const under = await page.locator('.kg-view .task-graph-board svg').evaluate(
    (el) => Number(getComputedStyle(el).zIndex))
  const over = await page.locator('.kg-view .graph-node').first().evaluate(
    (el) => Number(getComputedStyle(el).zIndex))
  expect(under).toBeLessThan(over)
  // With entities on the board the description is gone, and with the board
  // up nothing says error — a failed poll must not bury it either.
  await expect(page.locator('.kg-about')).toHaveCount(0)
  await expect(page.locator('.error-note')).toHaveCount(0)
})

test('the graph opens at 100%, not shrunk to fit', async ({ page }) => {
  await open(page)
  await expect(page.locator('.zoom-pct')).toHaveText('100%')
})

test('search shows the nodes and edges whose words match', async ({ page }) => {
  await open(page)
  const search = page.locator('.kg-view input[type="search"]')
  await search.fill('Augustus')
  // Augustus matches by name; the edge to him matches through its endpoint,
  // and the entities it joins stay so the edge is not left hanging.
  await expect(page.locator('.graph-node', { hasText: 'Augustus' })).toBeVisible()
  await expect(page.locator('.graph-node', { hasText: 'Rome' })).toBeVisible()
  await expect(page.locator('.graph-node', { hasText: 'Carthage' })).toHaveCount(0)
  await expect(page.locator('.task-graph-label', { hasText: 'ruled' })).toBeVisible()
  await expect(page.locator('.task-graph-label', { hasText: 'fought' })).toHaveCount(0)
  await expect(counts(page)).toContainText('2 of 4 entities, 1 of 3 relations')
  // Any word: "rome augustus" also brings the Rome edges.
  await search.fill('rome augustus')
  await expect(page.locator('.graph-node', { hasText: 'Carthage' })).toBeVisible()
  await expect(counts(page)).toContainText('3 of 4 entities, 2 of 3 relations')
  // Clearing brings the whole graph back.
  await search.fill('')
  await expect(counts(page)).toContainText('4 of 4 entities, 3 of 3 relations')
})

test('the epoch filter shows one epoch', async ({ page }) => {
  await open(page)
  await page.locator('.cost-filter summary', { hasText: 'All epochs' }).click()
  await page.locator('.cost-filter-menu label', { hasText: 'Ancient' }).click()
  // Crete and its traded_with arrow are in the other epoch.
  await expect(page.locator('.graph-node', { hasText: 'Crete' })).toHaveCount(0)
  await expect(page.locator('.task-graph-label', { hasText: 'traded_with' })).toHaveCount(0)
  await expect(counts(page)).toContainText('3 of 4 entities, 2 of 3 relations')
})

test('the type filter shows the entities of the chosen types', async ({ page }) => {
  await open(page)
  await page.locator('.cost-filter summary', { hasText: 'All types' }).click()
  await page.locator('.cost-filter-menu label', { hasText: 'figure' }).click()
  // Only Augustus is a figure — and the edges he stands in run to
  // civilizations: an edge to a filtered-out entity is not one the view shows.
  await expect(page.locator('.graph-node', { hasText: 'Augustus' })).toBeVisible()
  await expect(page.locator('.graph-node', { hasText: 'Rome' })).toHaveCount(0)
  await expect(page.locator('.task-graph-label', { hasText: 'ruled' })).toHaveCount(0)
  await expect(counts(page)).toContainText('1 of 4 entities, 0 of 3 relations')
  // The three civilizations come back as a set — and the edges between them,
  // but not the one that ran to the figure.
  await page.locator('.cost-filter-menu label', { hasText: 'figure' }).click()
  await page.locator('.cost-filter-menu label', { hasText: 'civilization' }).click()
  await expect(page.locator('.graph-node', { hasText: 'Rome' })).toBeVisible()
  await expect(page.locator('.graph-node', { hasText: 'Augustus' })).toHaveCount(0)
  await expect(page.locator('.task-graph-label', { hasText: 'fought' })).toBeVisible()
  await expect(page.locator('.task-graph-label', { hasText: 'ruled' })).toHaveCount(0)
  await expect(counts(page)).toContainText('3 of 4 entities, 2 of 3 relations')
  // …and "All types" brings the whole graph back.
  await page.locator('.cost-filter-menu button', { hasText: 'All types' }).click()
  await expect(counts(page)).toContainText('4 of 4 entities, 3 of 3 relations')
})

test('an empty graph explains itself', async ({ page }) => {
  kgFixture = { project: 'alpha', nodes: [], edges: [] }
  await open(page)
  await expect(page.locator('.graph-node')).toHaveCount(0)
  await expect(page.locator('section.kg-view')).toContainText('The knowledge graph is empty')
  await expect(page.locator('.kg-about')).toBeVisible()
})

test('a load that fails says so, while there is no graph', async ({ page }) => {
  kgFails = true
  await open(page)
  await expect(page.locator('.error-note')).toBeVisible()
  await expect(page.locator('.kg-about')).toHaveCount(0)
})

test('clicking an entity reads it beside the graph', async ({ page }) => {
  await open(page)
  await page.locator('.graph-node', { hasText: 'Rome' }).click()
  const detail = page.locator('.kg-detail')
  await expect(detail).toBeVisible()
  await expect(detail.locator('.kg-desc')).toHaveText('about Rome')
  await expect(detail.locator('.kg-relations')).toContainText('Rome —ruled→ Augustus')
  await expect(detail.locator('.kg-relations')).toContainText('Rome —fought→ Carthage')
  // Clicking it again closes the pane.
  await page.locator('.graph-node', { hasText: 'Rome' }).click()
  await expect(detail).toHaveCount(0)
})

test('the period control shows only what was added in the window', async ({ page }) => {
  await open(page)
  await page.locator('.graph-period .segmented button', { hasText: '24h' }).click()
  // Crete and its traded_with arrow are ten days old: out of the window.
  await expect(page.locator('.graph-node', { hasText: 'Crete' })).toHaveCount(0)
  await expect(page.locator('.task-graph-label', { hasText: 'traded_with' })).toHaveCount(0)
  await expect(counts(page)).toContainText('3 of 4 entities, 2 of 3 relations')
  // The 30d window holds them again.
  await page.locator('.graph-period .segmented button', { hasText: '30d' }).click()
  await expect(page.locator('.graph-node', { hasText: 'Crete' })).toBeVisible()
  await expect(counts(page)).toContainText('4 of 4 entities, 3 of 3 relations')
  // Stepping back lands on a window nothing was added in.
  await page.locator('.graph-days button', { hasText: '‹' }).click()
  await expect(counts(page)).toContainText('0 of 4 entities, 0 of 3 relations')
  await expect(page.locator('section.kg-view')).toContainText('Nothing matches these filters')
  // …and "Now" steps back to the present window.
  await page.locator('.graph-days button', { hasText: 'Now' }).click()
  await expect(counts(page)).toContainText('4 of 4 entities, 3 of 3 relations')
})

test('the author filter shows only the edges those usernames added', async ({ page }) => {
  await open(page)
  await page.locator('.cost-filter summary', { hasText: 'All authors' }).click()
  await page.locator('.cost-filter-menu label', { hasText: 'stefana' }).click()
  await expect(page.locator('.task-graph-label', { hasText: 'fought' })).toBeVisible()
  await expect(page.locator('.task-graph-label', { hasText: 'ruled' })).toHaveCount(0)
  await expect(page.locator('.task-graph-label', { hasText: 'traded_with' })).toHaveCount(0)
  await expect(counts(page)).toContainText('4 of 4 entities, 1 of 3 relations')
})
