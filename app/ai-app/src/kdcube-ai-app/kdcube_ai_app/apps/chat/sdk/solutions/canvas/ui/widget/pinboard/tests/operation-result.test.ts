// Run: node --experimental-strip-types --test tests/*.test.ts   (Node 22.6 or newer; no dependencies)
import { test } from 'node:test'
import assert from 'node:assert/strict'

import { requireOperationOk, unwrapOperationResponse } from '../src/api/operationResult.ts'

test('a delete that found no board is a failure with the store error', () => {
  assert.throws(() => requireOperationOk('canvas_delete', { ok: false, user_id: 'u', error: 'canvas not found' }),
    /canvas not found/)
})

test('an archive that changed nothing is a failure', () => {
  assert.throws(() => requireOperationOk('canvas_archive', { ok: false }), /canvas_archive did not apply/)
})

test('a successful delete passes through unchanged', () => {
  const result = { ok: true, canvas_id: 'cnv:u:demo-board', canvas_name: 'demo-board' }
  assert.equal(requireOperationOk('canvas_delete', result), result)
})

test('reads are not judged by ok', () => {
  const result = { ok: false, results: [] }
  assert.equal(requireOperationOk('canvas_search', result), result)
})

test('the real envelope: a not-found delete inside {canvas_delete: ...} is a failure', () => {
  const payload = { canvas_delete: { ok: false, user_id: 'u', error: 'canvas not found' } }
  assert.throws(() => requireOperationOk('canvas_delete', unwrapOperationResponse('canvas_delete', payload)),
    /canvas not found/)
})

test('the real envelope: a deleted board passes', () => {
  const payload = { canvas_delete: { ok: true, user_id: 'u', canvas_id: 'cnv:u:demo-board', canvas_name: 'demo-board' } }
  const result = requireOperationOk('canvas_delete', unwrapOperationResponse('canvas_delete', payload))
  assert.equal((result as { ok: boolean }).ok, true)
})
