import assert from 'node:assert/strict'
import { test } from 'node:test'
import { cardApprovalConsentOpen, cardApprovalsTurnedOn } from '../dist/chat/index.js'

const RESOURCE = 'https://hub.example/named_services'
const inventory = {
  agent: 'a',
  tools: [],
  mcp: [],
  agent_card_client_id: 'kdcube-agent:workspace@1-0:a',
  named_services: [{
    namespace: 'task',
    realm: {
      operations: [
        { name: 'object.get' },
        { name: 'object.upsert', needs_card_approval: true, card_resource: RESOURCE },
        { name: 'object.delete', needs_card_approval: true, card_resource: RESOURCE, authority_state: 'not_allowed' },
      ],
      actions: [{ name: 'close', needs_card_approval: true, card_resource: RESOURCE }],
    },
  }],
}

test('a Save that turns on an operation the Card lacks names it for approval', () => {
  const before = { named_services: { task: ['object.upsert', 'object.action.close', 'object.get'] } }
  const after = { named_services: { task: ['object.action.close'] } }
  assert.deepEqual(cardApprovalsTurnedOn(inventory, before, after), [
    { namespace: 'task', operation: 'object.upsert', resource: RESOURCE },
  ])
})

test('an operation already on, still off, or not permitted asks nothing', () => {
  const allOn = { named_services: {} }
  assert.deepEqual(cardApprovalsTurnedOn(inventory, allOn, allOn), [])
  const off = { named_services: { task: true } }
  assert.deepEqual(cardApprovalsTurnedOn(inventory, off, off), [])
  // The not-permitted row is the administrator's, never the user's approval.
  const deleteOn = cardApprovalsTurnedOn(inventory, off, { named_services: { task: ['object.upsert', 'object.action.close'] } })
  assert.deepEqual(deleteOn, [])
})

test('a whole service turned on asks for the action the Card lacks', () => {
  const approvals = cardApprovalsTurnedOn(inventory, { named_services: { task: true } }, { named_services: {} })
  assert.deepEqual(approvals.map((item) => item.operation), ['object.upsert', 'object.action.close'])
})

test('the Card consent opens for the first approval with the conversation', () => {
  const open = cardApprovalConsentOpen({
    agentClientId: inventory.agent_card_client_id,
    approvals: [{ namespace: 'task', operation: 'object.upsert', resource: RESOURCE }],
    conversationId: 'c1',
  })
  assert.equal(open.tab, 'delegated_by_kdcube')
  assert.equal(open.params.agent_card_consent, '1')
  assert.equal(open.params.agent_client_id, inventory.agent_card_client_id)
  assert.equal(open.params.resource, RESOURCE)
  assert.equal(open.params.namespace, 'task')
  assert.equal(open.params.operation, 'object.upsert')
  assert.equal(open.params.conversation_id, 'c1')
  assert.equal(cardApprovalConsentOpen({ agentClientId: '', approvals: [{ namespace: 'task', operation: 'x', resource: RESOURCE }] }), null)
  assert.equal(cardApprovalConsentOpen({ agentClientId: 'kdcube-agent:x', approvals: [] }), null)
})
