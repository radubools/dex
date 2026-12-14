/**
 * Input and output tokens per second (the server's throughput.py).
 *
 * Every model call the runner times adds its tokens and the seconds they took
 * to a `cost` event. A rate is always tokens over seconds summed over a span,
 * never an average of rates: one slow call of five tokens says less than a fast
 * one of five thousand.
 */
import type { ProxyStats } from './types'

/** One timed change, as a `cost` event carries it: `start` is when its
 * tokens and seconds were spent from (its end is `ts`); older events lack it. */
export type SpeedSample = { ts: number; in: number; inS: number; out: number; outS: number; start?: number }

/** How far back the task panel's figure looks, in seconds. */
export const WINDOW_S = 60

/** Tokens per second, or null with nothing timed. */
export function rate(tokens: number, seconds: number): number | null {
  return seconds > 0 && tokens > 0 ? tokens / seconds : null
}

/**
 * The moving aggregate over the window ending `now` (seconds since the epoch).
 * A sample's whole duration is not its own: a 90-second call's seconds and
 * tokens are spread over the minute it covers, so each sample counts only the
 * fraction of its timed span that falls inside the window — a long call
 * contributes what it did in the last minute, and gives way to the next one
 * gradually instead of flooding in at its end and vanishing in a cliff. A
 * sample's span is its own seconds, ending at `ts` (`start` is when they
 * began, where the event carries it).
 */
export function windowRates(samples: SpeedSample[] | undefined, now: number, window = WINDOW_S) {
  const lo = now - window
  let tin = 0, sin = 0, tout = 0, sout = 0
  for (const s of samples ?? []) {
    if (s.ts < lo || s.ts > now + 5) continue
    // The fraction of the sample inside the window: its seconds ended at `ts`
    // and began at `start` (or at the latest when its own seconds allow). An
    // older event without `start` counts whole, as before.
    let f = 1
    const secs = s.inS + s.outS
    if (secs > 0 && s.start != null) {
      const start = Math.max(s.start, s.ts - secs)
      f = Math.min(1, Math.max(0, (s.ts - Math.max(start, lo)) / secs))
    }
    tin += s.in * f; sin += s.inS * f; tout += s.out * f; sout += s.outS * f
  }
  return { in: rate(tin, sin), out: rate(tout, sout) }
}

/**
 * A task's token rates from the model router's own counts of its requests (a
 * `proxy_stats` event): the input it read uncached over the seconds it spent
 * reading prompts, and what it wrote over the seconds it spent generating. The
 * agent's own reports of a local model's tokens add up wrong; these are the
 * server's. Null where nothing has been timed yet.
 */
export function proxyRates(p: ProxyStats | undefined): { in: number | null; out: number | null } {
  if (!p) return { in: null, out: null }
  const tin = p.prefillTokens > 0 ? p.prefillTokens : p.inTokens - p.cachedTokens
  return { in: rate(tin, p.prefillMs / 1000), out: rate(p.outTokens, p.decodeMs / 1000) }
}

/** Keeps what the window can still use: the newest sample's minute. */
export function trimmed(samples: SpeedSample[], window = WINDOW_S): SpeedSample[] {
  const newest = samples.reduce((a, s) => Math.max(a, s.ts), 0)
  return samples.filter((s) => s.ts >= newest - window)
}

/** '1.2k', '45', '3.4': short enough for a status line. */
export function formatRate(r: number | null): string {
  if (r == null) return '–'
  if (r >= 10_000) return `${Math.round(r / 1000)}k`
  if (r >= 1000) return `${(r / 1000).toFixed(1)}k`
  if (r >= 10) return String(Math.round(r))
  return r.toFixed(1)
}
