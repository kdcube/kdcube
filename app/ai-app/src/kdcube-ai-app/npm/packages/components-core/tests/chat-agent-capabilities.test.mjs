import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  applySelectionPatch,
  chatActions,
  chatReducer,
  createLatestCapabilityRequestRunner,
  fetchAgentCapabilities,
  initialState,
  isModelPicked,
  mergeSelectionPatches,
  shouldStartCapabilityRequest,
  submitAgentSelectionUpdate,
  toolGroupState,
  toolGroupTogglePatch,
  toolTogglePatch,
} from '../dist/chat/index.js'

test('a forced scoped capability request supersedes an in-flight unscoped request', async () => {
  assert.equal(shouldStartCapabilityRequest('loading', false), false)
  assert.equal(shouldStartCapabilityRequest('loading', true), true)
  const runner = createLatestCapabilityRequestRunner()
  let resolveUnscoped
  let resolveScoped
  const unscopedResponse = new Promise((resolve) => { resolveUnscoped = resolve })
  const scopedResponse = new Promise((resolve) => { resolveScoped = resolve })
  const applied = []
  const rejected = []
  const handlers = {
    apply: (value) => applied.push(value),
    reject: (error) => rejected.push(error),
  }

  const unscoped = runner.run(() => unscopedResponse, handlers)
  const scoped = runner.run(() => scopedResponse, handlers)

  resolveScoped({ scope: 'conversation', conversationId: 'conv-42' })
  assert.equal(await scoped, 'applied')
  resolveUnscoped({ scope: 'agent_base' })
  assert.equal(await unscoped, 'stale')
  assert.deepEqual(applied, [{ scope: 'conversation', conversationId: 'conv-42' }])
  assert.deepEqual(rejected, [])
})

const webGroup = {
  alias: 'web_tools',
  name: 'web',
  kind: 'python',
  system: false,
  tools: [
    { name: 'web_search', description: 'Search the web.' },
    { name: 'web_fetch', description: 'Fetch a page.' },
  ],
}

test('applySelectionPatch mirrors the server merge semantics', () => {
  let disabled = {}
  disabled = applySelectionPatch(disabled, { tools: { gmail: true } })
  assert.deepEqual(disabled, { tools: { gmail: true } })

  disabled = applySelectionPatch(disabled, { mcp: { knowledge: true }, skills: { 'public.a': true } })
  assert.deepEqual(disabled, { tools: { gmail: true }, mcp: { knowledge: true }, skills: ['public.a'] })

  // false re-enables; other toggles stay.
  disabled = applySelectionPatch(disabled, { tools: { gmail: false }, skills: { 'public.a': false } })
  assert.deepEqual(disabled, { mcp: { knowledge: true } })

  // A name list replaces; an empty list re-enables.
  disabled = applySelectionPatch(disabled, { tools: { web_tools: ['web_search'] } })
  assert.deepEqual(disabled.tools, { web_tools: ['web_search'] })
  disabled = applySelectionPatch(disabled, { tools: { web_tools: [] } })
  assert.equal(disabled.tools, undefined)
})

test('mergeSelectionPatches keeps the latest toggle per key', () => {
  const merged = mergeSelectionPatches(
    { tools: { gmail: true, web_tools: ['web_search'] }, skills: { 'public.a': true } },
    { tools: { gmail: false }, named_services: { task: true }, skills: { 'public.b': true } },
  )
  assert.deepEqual(merged, {
    tools: { gmail: false, web_tools: ['web_search'] },
    named_services: { task: true },
    skills: { 'public.a': true, 'public.b': true },
  })
})

test('conversation target toggles only narrow the visible target choice', () => {
  const disabled = applySelectionPatch({}, { conversation_targets: { 'workspace@1-0': true } })
  assert.deepEqual(disabled, { conversation_targets: { 'workspace@1-0': true } })
  assert.deepEqual(
    mergeSelectionPatches(
      { conversation_targets: { 'workspace@1-0': true } },
      { conversation_targets: { 'workspace@1-0': false } },
    ),
    { conversation_targets: { 'workspace@1-0': false } },
  )
  assert.deepEqual(
    applySelectionPatch(disabled, { conversation_targets: { 'workspace@1-0': false } }),
    {},
  )
})

test('tool toggles collapse to minimal group form', () => {
  // Nothing disabled -> disabling one tool stores a name list.
  assert.deepEqual(toolTogglePatch(webGroup, {}, 'web_search'), {
    tools: { web_tools: ['web_search'] },
  })
  // Disabling the last remaining tool collapses to the whole-group form.
  assert.deepEqual(
    toolTogglePatch(webGroup, { tools: { web_tools: ['web_search'] } }, 'web_fetch'),
    { tools: { web_tools: true } },
  )
  // Whole group off; re-enabling one leaves the others in a name list.
  assert.deepEqual(
    toolTogglePatch(webGroup, { tools: { web_tools: true } }, 'web_search'),
    { tools: { web_tools: ['web_fetch'] } },
  )
  // Re-enabling the only disabled tool clears the entry.
  assert.deepEqual(
    toolTogglePatch(webGroup, { tools: { web_tools: ['web_search'] } }, 'web_search'),
    { tools: { web_tools: false } },
  )
})

test('group state and master toggle', () => {
  assert.equal(toolGroupState(webGroup, {}), 'on')
  assert.equal(toolGroupState(webGroup, { tools: { web_tools: true } }), 'off')
  assert.equal(toolGroupState(webGroup, { tools: { web_tools: ['web_search'] } }), 'partial')
  assert.equal(toolGroupState(webGroup, { tools: { web_tools: ['web_search', 'web_fetch'] } }), 'off')
  // System groups are always on regardless of any (clamped-away) record.
  assert.equal(toolGroupState({ ...webGroup, system: true }, { tools: { web_tools: true } }), 'on')

  assert.deepEqual(toolGroupTogglePatch(webGroup, {}), { tools: { web_tools: true } })
  assert.deepEqual(
    toolGroupTogglePatch(webGroup, { tools: { web_tools: ['web_search'] } }),
    { tools: { web_tools: false } },
  )
})

test('capabilities slice: load, optimistic patch, save reconcile', () => {
  assert.deepEqual(initialState.capabilities, {
    status: 'idle',
    error: null,
    agent: null,
    agentCardId: null,
    inventory: null,
    disabled: {},
    baseDisabled: {},
    agentBaseDisabled: {},
    scope: null,
    model: null,
    instructions: null,
    presentation: null,
    cachePolicy: null,
    pending: null,
    dirty: false,
    saving: false,
    saveError: null,
    authorityUpdating: false,
  })

  let state = chatReducer(initialState, chatActions.capabilitiesLoading())
  assert.equal(state.capabilities.status, 'loading')

  const inventory = { agent: 'main', tools: [webGroup], mcp: [], named_services: [], skills: [] }
  state = chatReducer(state, chatActions.capabilitiesLoaded({
    agent: 'main',
    agentCardId: 'agent-card-main',
    inventory,
    disabled: { mcp: { knowledge: true } },
    baseDisabled: { tools: { web_tools: true } },
    agentBaseDisabled: {},
    scope: {
      kind: 'conversation',
      conversation_id: 'conv-1',
      capabilities_editable: true,
      agent_card_revision: 7,
    },
  }))
  assert.equal(state.capabilities.status, 'ready')
  assert.equal(state.capabilities.agent, 'main')
  assert.equal(state.capabilities.agentCardId, 'agent-card-main')
  assert.deepEqual(state.capabilities.disabled, { mcp: { knowledge: true } })
  assert.deepEqual(state.capabilities.baseDisabled, { tools: { web_tools: true } })
  assert.equal(state.capabilities.scope.kind, 'conversation')
  assert.equal(state.capabilities.scope.agent_card_revision, 7)

  state = chatReducer(state, chatActions.capabilitiesPatchApplied({ tools: { web_tools: true } }))
  assert.deepEqual(state.capabilities.disabled, { mcp: { knowledge: true }, tools: { web_tools: true } })
  assert.equal(state.capabilities.dirty, true)

  // Server reconcile wins (e.g. clamped record).
  state = chatReducer(state, chatActions.capabilitiesSelectionSaved({ disabled: { tools: { web_tools: true } } }))
  assert.deepEqual(state.capabilities.disabled, { tools: { web_tools: true } })
  assert.equal(state.capabilities.dirty, false)
  assert.equal(state.capabilities.saving, false)

  state = chatReducer(state, chatActions.capabilitiesSaveError('offline'))
  assert.equal(state.capabilities.saveError, 'offline')
  // The next optimistic toggle clears the stale save error.
  state = chatReducer(state, chatActions.capabilitiesPatchApplied({ tools: { web_tools: false } }))
  assert.equal(state.capabilities.saveError, null)

  state = chatReducer(state, chatActions.capabilitiesReset())
  assert.deepEqual(state.capabilities, initialState.capabilities)
})

test('starting a scoped load clears the previously resolved scope', () => {
  const ready = chatReducer(initialState, chatActions.capabilitiesLoaded({
    agent: 'main',
    inventory: { agent: 'main', tools: [], mcp: [], named_services: [], skills: [] },
    disabled: {},
    scope: {
      kind: 'agent_base',
      conversation_id: '',
      capabilities_editable: true,
    },
  }))

  const loading = chatReducer(ready, chatActions.capabilitiesLoading())

  assert.equal(loading.capabilities.status, 'loading')
  assert.equal(loading.capabilities.scope, null)
  assert.equal(loading.capabilities.inventory, null)
})

test('capabilities load error is quiet state, not a throw', () => {
  const state = chatReducer(initialState, chatActions.capabilitiesLoadError('boom'))
  assert.equal(state.capabilities.status, 'error')
  assert.equal(state.capabilities.error, 'boom')
})

test('model pick: merge, optimistic state, reconcile', () => {
  // Patch merge carries the pick; later wins; null (clear) survives merge.
  const merged = mergeSelectionPatches(
    { tools: { gmail: true }, model: { provider: 'anthropic', model: 'claude-sonnet-4-6' } },
    { model: { provider: 'anthropic', model: 'claude-haiku-4-5-20251001' } },
  )
  assert.deepEqual(merged.model, { provider: 'anthropic', model: 'claude-haiku-4-5-20251001' })
  assert.deepEqual(merged.tools, { gmail: true })
  assert.equal(mergeSelectionPatches({ model: merged.model }, { model: null }).model, null)
  // A toggles-only later patch keeps the earlier pending pick.
  assert.deepEqual(
    mergeSelectionPatches({ model: merged.model }, { mcp: { knowledge: true } }).model,
    merged.model,
  )

  // Slice: optimistic pick + server reconcile + load carries the pick.
  assert.equal(initialState.capabilities.model, null)
  let state = chatReducer(initialState, chatActions.capabilitiesPatchApplied({
    model: { provider: 'anthropic', model: 'claude-haiku-4-5-20251001' },
  }))
  assert.deepEqual(state.capabilities.model, { provider: 'anthropic', model: 'claude-haiku-4-5-20251001' })
  // A toggle patch without a model key keeps the pick.
  state = chatReducer(state, chatActions.capabilitiesPatchApplied({ tools: { gmail: true } }))
  assert.deepEqual(state.capabilities.model, { provider: 'anthropic', model: 'claude-haiku-4-5-20251001' })
  state = chatReducer(state, chatActions.capabilitiesSelectionSaved({ disabled: {}, model: null }))
  assert.equal(state.capabilities.model, null)
  state = chatReducer(state, chatActions.capabilitiesLoaded({
    agent: 'main',
    inventory: { agent: 'main', tools: [], mcp: [], named_services: [], skills: [] },
    disabled: {},
    model: { provider: 'anthropic', model: 'claude-sonnet-4-6' },
  }))
  assert.deepEqual(state.capabilities.model, { provider: 'anthropic', model: 'claude-sonnet-4-6' })
})

test('isModelPicked matches on model id and compatible provider', () => {
  const row = { model: 'claude-sonnet-4-6', provider: 'anthropic', label: 'Sonnet 4.6' }
  assert.equal(isModelPicked({ provider: 'anthropic', model: 'claude-sonnet-4-6' }, row), true)
  assert.equal(isModelPicked({ provider: '', model: 'claude-sonnet-4-6' }, row), true)
  assert.equal(isModelPicked({ provider: 'openai', model: 'claude-sonnet-4-6' }, row), false)
  assert.equal(isModelPicked(null, row), false)
})

test('instruction profile pick: merge, optimistic state, and save reconcile', () => {
  assert.equal(
    mergeSelectionPatches({ instructions: 'lite' }, { tools: { web_tools: true } }).instructions,
    'lite',
  )
  assert.equal(
    mergeSelectionPatches({ instructions: 'lite' }, { instructions: null }).instructions,
    null,
  )

  let state = chatReducer(initialState, chatActions.capabilitiesPatchApplied({ instructions: 'lite' }))
  assert.equal(state.capabilities.instructions, 'lite')
  assert.equal(state.capabilities.dirty, true)
  state = chatReducer(state, chatActions.capabilitiesSelectionSaved({ disabled: {}, instructions: 'lite' }))
  assert.equal(state.capabilities.instructions, 'lite')
  assert.equal(state.capabilities.dirty, false)
})

test('capability transport identifies the chat composer surface', async () => {
  const originalFetch = globalThis.fetch
  let submitted = null
  globalThis.fetch = async (_url, init) => {
    submitted = JSON.parse(String(init?.body || '{}'))
    return {
      ok: true,
      status: 200,
      statusText: 'OK',
      json: async () => ({ ok: true, agent: 'main', selection: {} }),
    }
  }
  const runtime = {
    baseUrl: 'https://example.invalid',
    tenant: 'tenant',
    project: 'project',
    bundleId: 'workspace@1-0',
    agentId: 'main',
    credentials: 'include',
    authHeaders: async (base) => new Headers(base),
    clientTimezone: () => ({ tz: 'UTC', utcOffsetMin: 0 }),
  }

  try {
    await fetchAgentCapabilities(runtime, 'main', 'conv-1')
  } finally {
    globalThis.fetch = originalFetch
  }

  assert.equal(submitted.data.caller_surface, 'chat_composer')
  assert.equal(submitted.data.conversation_id, 'conv-1')
})

test('selection transport sends instructions as a pick, not inside disabled', async () => {
  const originalFetch = globalThis.fetch
  let submitted = null
  globalThis.fetch = async (_url, init) => {
    submitted = JSON.parse(String(init?.body || '{}'))
    return {
      ok: true,
      status: 200,
      statusText: 'OK',
      json: async () => ({
        ok: true,
        agent: 'main',
        selection: { disabled: { tools: { web_tools: true } }, instructions: 'lite' },
      }),
    }
  }
  const runtime = {
    baseUrl: 'https://example.invalid',
    tenant: 'tenant',
    project: 'project',
    bundleId: 'workspace@1-0',
    agentId: 'main',
    credentials: 'include',
    authHeaders: async (base) => new Headers(base),
    clientTimezone: () => ({ tz: 'UTC', utcOffsetMin: 0 }),
  }

  try {
    await submitAgentSelectionUpdate(runtime, 'main', {
      tools: { web_tools: true },
      instructions: 'lite',
    }, { conversationId: 'conv-1' })
  } finally {
    globalThis.fetch = originalFetch
  }

  assert.equal(submitted.data.instructions, 'lite')
  assert.deepEqual(submitted.data.disabled, { tools: { web_tools: true } })
  assert.equal(submitted.data.caller_surface, 'chat_composer')
  assert.equal(submitted.data.conversation_id, 'conv-1')
  assert.equal(Object.hasOwn(submitted.data.disabled, 'instructions'), false)
})

test('selection transport does not invent a capability write for a model-only save', async () => {
  const originalFetch = globalThis.fetch
  let submitted = null
  globalThis.fetch = async (_url, init) => {
    submitted = JSON.parse(String(init?.body || '{}'))
    return {
      ok: true,
      status: 200,
      statusText: 'OK',
      json: async () => ({ ok: true, agent: 'main', selection: { model: null } }),
    }
  }
  const runtime = {
    baseUrl: 'https://example.invalid',
    tenant: 'tenant',
    project: 'project',
    bundleId: 'workspace@1-0',
    agentId: 'main',
    credentials: 'include',
    authHeaders: async (base) => new Headers(base),
    clientTimezone: () => ({ tz: 'UTC', utcOffsetMin: 0 }),
  }

  try {
    await submitAgentSelectionUpdate(runtime, 'main', { model: null })
  } finally {
    globalThis.fetch = originalFetch
  }

  assert.equal(submitted.data.model, null)
  assert.equal(Object.hasOwn(submitted.data, 'disabled'), false)
})
