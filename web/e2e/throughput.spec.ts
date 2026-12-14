// The task panel's "tokens/sec, last 60 s" (web/src/throughput.ts and the
// `cost` event's sample in web/src/store.ts): a call's whole duration is not
// its own in the window — a 90-second call counts only the part of its span
// inside the trailing minute, so a long call blended with a fast one shows
// what the last minute did, not the two calls' whole totals.
//
//   npx playwright test --config web/playwright.config.ts throughput
import { expect, test } from '@playwright/test'
import { initialState, reduce } from '../src/store'
import { windowRates } from '../src/throughput'
import type { Task } from '../src/types'

const now = Math.floor(Date.now() / 1000)

// ---------------------------------------------------------------- the window

const NOW = 1_000_000

test('a long call counts only the part of its span inside the window', () => {
  // A 90-second call at 10 t/s that ended at NOW: 60 of its seconds are in
  // the window, at its own rate.
  const long = [{ ts: NOW, in: 900, inS: 90, out: 0, outS: 0, start: NOW - 90 }]
  expect(windowRates(long, NOW)).toEqual({ in: 10, out: null })
  // Half a minute later 30 of its seconds remain in the window — still at its
  // rate, not all of it still counted.
  expect(windowRates(long, NOW + 30)).toEqual({ in: 10, out: null })
  // A minute after it ended, none of its span is in the window: nothing shown.
  expect(windowRates(long, NOW + 91)).toEqual({ in: null, out: null })
})

test('a long and a short call blend by what each did inside the window', () => {
  // Not the two calls' whole totals over their whole seconds (20 t/s), but
  // what the last minute holds: 60 s of the slow call and 5 s of the fast one.
  const samples = [
    { ts: NOW, in: 900, inS: 90, out: 0, outS: 0, start: NOW - 90 },
    { ts: NOW, in: 1000, inS: 5, out: 0, outS: 0, start: NOW - 5 },
  ]
  expect(windowRates(samples, NOW)!.in).toBeCloseTo(1600 / 65, 5)
})

test('an event without a start counts whole, as before', () => {
  // Cost events stored before the window carried no start: they cannot be
  // clipped, and count as they always did.
  const samples = [{ ts: NOW, in: 900, inS: 90, out: 0, outS: 0 }]
  expect(windowRates(samples, NOW)).toEqual({ in: 10, out: null })
})

// ------------------------------------------------------- event to sample to rate

const task: Task = {
  id: 'clip', threadId: 't1', title: 'Clip task', slug: 'clip', problem: 'Make it.', state: 'running',
  activity: 'Working', createdAt: now - 600, startedAt: now - 600, finishedAt: null, error: null,
  costUsd: 0.1, turns: 3, outputDir: 'alpha/clip', artifacts: [], pending: [], attempt: 1,
  parentId: null, sessionId: null, resumedFrom: null, outputSlug: 'clip', project: 'alpha',
  model: 'claude-opus-5-5', costIsEstimate: true, canResume: false, canRerun: false,
  canRestart: false, canPause: true, canContinue: false, canArchive: false,
}
// A 90-second call at 10 t/s and a 5-second one at 200 t/s, both timed at
// now-5: the last minute holds 60 s of the slow one and 5 s of the fast one.
const cost = (seq: number, start: number, throughput: { in: number; inS: number }) => ({
  type: 'cost' as const, taskId: 'clip', seq, ts: now - 5, costUsd: 0.1, estimate: true,
  throughput: { in: throughput.in, inS: throughput.inS, out: 0, outS: 0, start },
})

test("the cost event's start reaches the sample the window clips with", () => {
  const state = reduce(reduce(initialState, { type: 'tasks', tasks: [task] }), {
    type: 'taskEvents',
    events: [cost(1, now - 95, { in: 900, inS: 90 }), cost(2, now - 10, { in: 1000, inS: 5 })],
  })
  const speed = state.tasks['clip'].speed
  expect(speed).toEqual([
    { ts: now - 5, in: 900, inS: 90, out: 0, outS: 0, start: now - 95 },
    { ts: now - 5, in: 1000, inS: 5, out: 0, outS: 0, start: now - 10 },
  ])
  // The panel's own reading: the window over the samples up to the latest one.
  const latest = (speed ?? []).reduce((a, s) => Math.max(a, s.ts), 0)
  expect(windowRates(speed, latest)!.in).toBeCloseTo(1600 / 65, 5)
})
