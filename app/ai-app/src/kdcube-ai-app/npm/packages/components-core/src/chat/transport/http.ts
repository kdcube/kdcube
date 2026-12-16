/**
 * Low-level HTTP helpers for the chat transport.
 *
 * Ported from the widget's `api/transport.ts`, with the `settings` singleton
 * replaced by an explicit `EngineRuntime` (passed in by the controller) and the
 * iframe/standalone-dev shortcuts dropped — those are host concerns, not the
 * engine's. Auth header building is async (token-mode callbacks).
 */
import type { EngineRuntime } from '../runtime.ts'

export async function buildRequestHeaders(runtime: EngineRuntime, base?: HeadersInit): Promise<Headers> {
  const headers = await runtime.authHeaders(base)
  const tz = runtime.clientTimezone()
  if (tz.tz) headers.set('X-User-Timezone', tz.tz)
  headers.set('X-User-UTC-Offset', String(tz.utcOffsetMin))
  return headers
}

export function resolveAbsoluteUrl(runtime: EngineRuntime, path: string): string {
  if (/^https?:\/\//i.test(path)) return path
  return `${runtime.baseUrl}${path.startsWith('/') ? path : `/${path}`}`
}

export function downloadBlobAsFile(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename
  anchor.rel = 'noopener'
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}

export function requireScope(runtime: EngineRuntime): { tenant: string; project: string } {
  const { tenant, project } = runtime
  if (!tenant || !project) {
    throw new Error('Tenant/project is not configured for this chat engine.')
  }
  return { tenant, project }
}

/** Canonical URL the platform serves a bundle widget at:
 *  `GET /api/integrations/bundles/{tenant}/{project}/{bundle_id}/widgets/{alias}`. */
export function bundleWidgetUrl(runtime: EngineRuntime, alias: string): string {
  const { tenant, project } = requireScope(runtime)
  return `${runtime.baseUrl}/api/integrations/bundles/${encodeURIComponent(tenant)}/${encodeURIComponent(project)}/${encodeURIComponent(runtime.bundleId)}/widgets/${encodeURIComponent(alias)}`
}

export async function fetchProfileSessionId(runtime: EngineRuntime, sessionId?: string | null): Promise<string> {
  if (sessionId) return sessionId
  return (await fetchProfile(runtime)).sessionId
}

export interface ProfileInfo {
  sessionId: string
  userId: string | null
  /** Server-authoritative identity. `'anonymous'` for unauthenticated visitors;
   *  an authenticated user type otherwise. May be null if the server omits it. */
  userType: string | null
  roles: string[]
  /** Set when the server answered the profile request with 429 or 503 (a throttle, or draining):
   *  the caller's identity is unknown, not anonymous. The other fields are empty. Retry after
   *  `retryAfterSeconds` (from `Retry-After`) rather than treating the caller as signed out. */
  unavailable?: { status: number; retryAfterSeconds: number | null }
}

/** Fetch the server profile. The server is the source of truth for whether the
 *  caller is anonymous — a host may render chat for everyone, but only an
 *  authenticated profile may open the stream and send. */
export async function fetchProfile(runtime: EngineRuntime): Promise<ProfileInfo> {
  const response = await fetch(`${runtime.baseUrl}/profile`, {
    method: 'GET',
    credentials: runtime.credentials,
    headers: await buildRequestHeaders(runtime, { 'Content-Type': 'application/json' }),
  })
  if (!response.ok) {
    // A 429 or 503 (a throttle, or ingress draining) says only "not now": a refusal
    // names nobody, because a CDN may serve one caller's error response to others.
    // Report that identity as unknown, never as anonymous, so a signed-in user is not
    // shown as signed out meanwhile. Any other failure (a 401 for an expired token)
    // means the caller is not signed in: report anonymous, without reading an
    // identity from the error body.
    if (response.status === 429 || response.status === 503) {
      const retryAfter = Number.parseInt(response.headers?.get?.('Retry-After') || '', 10)
      return {
        sessionId: '',
        userId: null,
        userType: null,
        roles: [],
        unavailable: {
          status: response.status,
          retryAfterSeconds: Number.isFinite(retryAfter) && retryAfter >= 0 ? retryAfter : null,
        },
      }
    }
    return { sessionId: '', userId: null, userType: 'anonymous', roles: [] }
  }

  const data = (await response.json()) as {
    session_id?: string | null
    user_id?: string | null
    userId?: string | null
    sub?: string | null
    id?: string | null
    user_type?: string | null
    roles?: unknown
  }
  if (!data.session_id) {
    throw new Error('Profile did not include a session id.')
  }
  return {
    sessionId: data.session_id,
    userId: String(data.user_id || data.userId || data.sub || data.id || '').trim() || null,
    userType: data.user_type ?? null,
    roles: Array.isArray(data.roles) ? data.roles.filter((r): r is string => typeof r === 'string') : [],
  }
}
