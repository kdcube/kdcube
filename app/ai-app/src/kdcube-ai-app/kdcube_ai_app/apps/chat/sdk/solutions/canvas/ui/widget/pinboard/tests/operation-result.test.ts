// Run: node --experimental-strip-types --test tests/*.test.ts   (Node 22.6 or newer; no dependencies)
import { test } from 'node:test'
import assert from 'node:assert/strict'

import { requireOperationOk } from '../src/api/operationResult.ts'

test('a delete that found no board is a failure with the store error', () => {
  assert.throws(() => requireOperationOk('canvas_delete', { ok: false, user_id: 'u', error: 'canvas not found' }),
    /canvas not found/)
})

test('an archive that changed nothing is a failure', () => {
  assert.throws(() => requireOperationOk('canvas_archive', { ok: false }), /canvas_archive did not apply/)
})

test('a successful delete passes through unchanged', () => {
  const result = { ok: true, canvas_id: 'cnv:u:w68', canvas_name: 'w68' }
  assert.equal(requireOperationOk('canvas_delete', result), result)
})

test('reads are not judged by ok', () => {
  const result = { ok: false, results: [] }
  assert.equal(requireOperationOk('canvas_search', result), result)
})
