// The Pub/Sub token kept for the session. No Firebase imports, so the
// application bundle can use it without carrying Firebase.
// Publishing needs a Google access token with the Pub/Sub scope, which
// Firebase hands over once, at sign-in, and does not refresh. It lasts an
// hour; past that, sending asks for it again (usually one click).
export const PUBSUB_SCOPE = 'https://www.googleapis.com/auth/pubsub'
export const TOKEN_KEY = 'dex-remote-pubsub-token'

export function rememberToken(token: string | undefined) {
  if (!token) return
  try {
    sessionStorage.setItem(TOKEN_KEY, JSON.stringify({ token, until: Date.now() + 55 * 60_000 }))
  } catch { /* private mode: asked again next time */ }
}

export function storedToken(): string | null {
  try {
    const saved = JSON.parse(sessionStorage.getItem(TOKEN_KEY) ?? 'null') as { token: string; until: number } | null
    return saved && saved.until > Date.now() ? saved.token : null
  } catch {
    return null
  }
}

export function forgetToken() {
  try { sessionStorage.removeItem(TOKEN_KEY) } catch { /* nothing kept */ }
}

/** Set when Google gave a token without the Pub/Sub scope (the person can
 *  untick it on Google's consent screen): the next sign-in asks Google to show
 *  that screen again rather than reuse the earlier answer. */
const CONSENT_KEY = 'dex-remote-pubsub-consent'

export function needConsent(): boolean {
  try { return sessionStorage.getItem(CONSENT_KEY) === '1' } catch { return false }
}

export function setNeedConsent(on: boolean) {
  try { on ? sessionStorage.setItem(CONSENT_KEY, '1') : sessionStorage.removeItem(CONSENT_KEY) } catch { /* nothing kept */ }
}

export const NO_PUBSUB =
  'Google did not give this page permission to send tasks. Click Send again and, in the Google window, ' +
  'tick the box for Pub/Sub ("View and manage Pub/Sub topics and subscriptions") before continuing.'

/** Whether an access token carries the Pub/Sub scope. Asks Google's tokeninfo
 *  (the token in a POST body, not the URL); when that cannot answer, says yes
 *  and leaves Pub/Sub to decide. */
export async function hasPubsubScope(token: string): Promise<boolean> {
  try {
    const reply = await fetch('https://www.googleapis.com/oauth2/v3/tokeninfo', {
      method: 'POST',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
      body: new URLSearchParams({ access_token: token }),
    })
    if (!reply.ok) return true
    const info = (await reply.json()) as { scope?: string }
    return String(info.scope ?? '').split(' ').includes(PUBSUB_SCOPE)
  } catch {
    return true
  }
}
