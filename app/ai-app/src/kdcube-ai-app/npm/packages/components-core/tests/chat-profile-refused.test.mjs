import assert from 'node:assert/strict'
import { test } from 'node:test'
import { fetchProfile } from '../dist/chat/index.js'

const runtime = {
  baseUrl: 'https://kdcube.test', tenant: 't', project: 'p', bundleId: 'app@1-0', credentials: 'include',
  authHeaders: async (base) => new Headers(base),
  clientTimezone: () => ({ tz: 'UTC', utcOffsetMin: 0 }),
  getTokens: async () => ({ accessToken: null, idToken: null }),
}

function answer(status, body, headers = {}) {
  globalThis.fetch = async () => ({
    ok: status >= 200 && status < 300,
    status,
    headers: new Headers(headers),
    json: async () => body,
  })
}

// A refusal names nobody (a CDN may serve one caller's error response to others), so a
// refused /profile must not be read as "anonymous": that would sign a throttled user out.
for (const status of [429, 503]) {
  test(`a ${status} /profile is an unknown identity, not an anonymous one`, async () => {
    answer(status, { detail: 'Hourly limit exceeded (493/120)' }, { 'Retry-After': '30' })
    const profile = await fetchProfile(runtime)
    assert.equal(profile.userType, null)
    assert.equal(profile.sessionId, '')
    assert.deepEqual(profile.unavailable, { status, retryAfterSeconds: 30 })
  })
}

test('a refusal that still carried an identity is not trusted for it', async () => {
  answer(429, { detail: { detail: 'limited', user_type: 'anonymous', session_id: 'someone-else' } })
  const profile = await fetchProfile(runtime)
  assert.equal(profile.userType, null)
  assert.equal(profile.sessionId, '')
  assert.deepEqual(profile.unavailable, { status: 429, retryAfterSeconds: null })
})

for (const status of [401, 403]) {
  test(`a ${status} /profile is anonymous, so the sign-in prompt shows`, async () => {
    answer(status, { detail: { detail: 'expired', user_type: 'registered', session_id: 'someone-else' } })
    const profile = await fetchProfile(runtime)
    assert.deepEqual(profile, { sessionId: '', userId: null, userType: 'anonymous', roles: [] })
  })
}

test('a successful /profile is read as before', async () => {
  answer(200, { session_id: 's1', user_id: 'u1', user_type: 'registered', roles: ['kdcube:role:chat-user'] })
  const profile = await fetchProfile(runtime)
  assert.deepEqual(profile, { sessionId: 's1', userId: 'u1', userType: 'registered', roles: ['kdcube:role:chat-user'] })
})
