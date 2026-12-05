import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  applyChatStep,
  createEmptyTurn,
  initialState,
} from '../dist/chat/index.js'

// Surfaced live: a v3 tool refusal (named_service_tool_not_allowed_for_client)
// carried a user fix pointing at the Capabilities panel, but no banner rose.
// The v3 runtime wraps a tool's value as {artifact_id, output, summary, error},
// and the banner finders did not look under `output`. SDK tool envelopes carry
// their value under `ret`, which the finders did not read either.

function baseState() {
  return {
    ...initialState,
    conversationId: 'conv-1',
    turns: [createEmptyTurn('turn-1', 1_000, 'hello')],
  }
}

function toolResultEnvelope(data) {
  return {
    type: 'chat.step',
    timestamp: '2026-12-04T16:13:16.000Z',
    service: { request_id: 'req:turn-1' },
    conversation: { session_id: 'session-1', conversation_id: 'conv-1', turn_id: 'turn-1' },
    event: { step: 'react.tool.result', status: 'error', title: 'Tool result', agent: 'react.tool' },
    data,
  }
}

// The shape of the live event's data (values shortened; no account data).
function liveRefusal({ actor = 'user', under = 'output' } = {}) {
  const value = {
    ok: false,
    error: 'named_service_tool_not_allowed_for_client',
    fix: {
      actor,
      summary: 'Turn on the conversation service for this agent in Capabilities.',
      surface: { kind: 'capabilities', section: 'services', entries: ['cnv'] },
    },
  }
  return {
    error_code: 'named_service_tool_not_allowed_for_client',
    result: [{
      artifact_id: 'named_services.search_objects',
      [under]: value,
      summary: 'The conversation service is not allowed for this agent.',
      error: 'named_service_tool_not_allowed_for_client',
    }],
  }
}

test('a capability fix under a v3 tool result output raises the Open Capabilities banner', () => {
  const shown = applyChatStep(baseState(), toolResultEnvelope(liveRefusal()))
  assert.equal(shown.banners.length, 1)
  const banner = shown.banners[0]
  assert.equal(banner.text, 'Turn on the conversation service for this agent in Capabilities.')
  assert.equal(banner.actionLabel, 'Open Capabilities')
  assert.deepEqual(banner.fixEntries, ['cnv'])
})

test('a capability fix under an SDK envelope ret raises the banner too', () => {
  const shown = applyChatStep(baseState(), toolResultEnvelope(liveRefusal({ under: 'ret' })))
  assert.equal(shown.banners.length, 1)
  assert.deepEqual(shown.banners[0].fixEntries, ['cnv'])
})

test('an agent-actor fix under output stays the model\'s reroute and raises no banner', () => {
  const shown = applyChatStep(baseState(), toolResultEnvelope(liveRefusal({ actor: 'agent' })))
  assert.equal(shown.banners.length, 0)
})

test('a connected-account consent payload under output raises its consent banner', () => {
  const data = {
    result: [{
      artifact_id: 'named_services.search_objects',
      output: {
        ok: false,
        error: { code: 'needs_connected_account_consent', message: 'Approve gmail:read for this agent.' },
        consent: {
          kind: 'delegated_to_kdcube.connected_account',
          provider_id: 'google',
          claims: ['gmail:read'],
          url: '/widgets/connections_settings?tab=delegated_to_kdcube&provider_id=google&claims=gmail:read',
          action_label: 'Approve access',
        },
      },
    }],
  }
  const shown = applyChatStep(baseState(), toolResultEnvelope(data))
  assert.equal(shown.banners.length, 1)
  assert.equal(shown.banners[0].actionLabel, 'Approve access')
  assert.deepEqual(shown.banners[0].consentClaims, ['gmail:read'])
})
