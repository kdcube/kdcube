import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  boardViewAfterUpdate,
  canvasFromListItem,
  canvasFromPatchEvent,
  canvasFromReadResponse,
  emptyCanvasDefinition,
  upsertCanvasDefinition,
} from '../dist/canvas/index.js'

test('upsertCanvasDefinition dedupes boards by name and prefers canonical ids', () => {
  const boards = [
    emptyCanvasDefinition('main'),
    { ...emptyCanvasDefinition('main'), id: 'cnv:user:main', revision: 2, cards: [] },
    emptyCanvasDefinition('demo-board'),
  ].reduce((current, board) => upsertCanvasDefinition(current, board), [])

  assert.deepEqual(boards.map((board) => board.name), ['main', 'demo-board'])
  assert.equal(boards.find((board) => board.name === 'main')?.id, 'cnv:user:main')
})

test('a board the server has not listed has a placeholder id, never the cnv:<name> ref as its id', () => {
  // `cnv:<name>` sent as canvas_id stored a new board under a key no other path derives, so a later
  // name-only write made a second board with the same name. The canvas host drops `canvas:` ids before a patch.
  for (const board of [emptyCanvasDefinition('Trip ideas'), canvasFromListItem({ canvas_name: 'Trip ideas' })]) {
    assert.equal(board.id, 'canvas:Trip ideas')
    assert.equal(board.ref, 'cnv:Trip ideas')
  }
  assert.equal(emptyCanvasDefinition('main', 'cnv:user:main').id, 'cnv:user:main')
  assert.equal(canvasFromListItem({ canvas_name: 'main', canvas_id: 'cnv:user:main' }).id, 'cnv:user:main')
})

test('a placeholder merged after the server id never replaces it', () => {
  const listed = upsertCanvasDefinition([], { ...emptyCanvasDefinition('main'), id: 'cnv:user:main', revision: 2 })
  const boards = upsertCanvasDefinition(listed, emptyCanvasDefinition('main'))
  assert.equal(boards.length, 1)
  assert.equal(boards[0].id, 'cnv:user:main')
})

test('a new revision of the same board keeps the open card and the trash panel', () => {
  // A save (the person's own, an agent's, another tab's) must not throw the person out of the card they work in.
  const view = { boardName: 'Trip ideas', openCardId: 'T1', trashOpen: true }
  assert.deepEqual(boardViewAfterUpdate(view, { boardName: 'Trip ideas', cardIds: ['T1', 'T2'], trashedCount: 1 }),
    { openCardId: 'T1', trashOpen: true })
})

test('the open card closes when it leaves the board, the trash panel when the trash is empty', () => {
  const view = { boardName: 'Trip ideas', openCardId: 'T1', trashOpen: true }
  assert.deepEqual(boardViewAfterUpdate(view, { boardName: 'Trip ideas', cardIds: ['T2'], trashedCount: 0 }),
    { openCardId: '', trashOpen: false })
})

test('another board starts with no open card and the trash panel closed', () => {
  const view = { boardName: 'Trip ideas', openCardId: 'T1', trashOpen: true }
  assert.deepEqual(boardViewAfterUpdate(view, { boardName: 'main', cardIds: ['T1'], trashedCount: 3 }),
    { openCardId: '', trashOpen: false })
})

test('canvasFromPatchEvent preserves comment bodies and counts', () => {
  const canvas = canvasFromPatchEvent({
    type: 'canvas.patch.applied',
    canvas_name: 'main',
    canvas_id: 'cnv:user:main',
    revision: 3,
    changed_cards: [
      {
        id: 'O7',
        kind: 'conversation',
        title: 'Membership Cancellation Inquiry',
        logical_path: 'conv:demo/main/abc',
        rect: { x: 20, y: 30, w: 240, h: 120 },
        comments: [{ id: 'comment_1', text: 'visible comment', actor: 'agent', created_at: 1782086400 }],
      },
    ],
  })

  assert.equal(canvas.cards[0].commentsCount, 1)
  assert.deepEqual(canvas.cards[0].comments, [
    { id: 'comment_1', text: 'visible comment', actor: 'agent', createdAt: 1782086400 },
  ])
})

test('canvasFromReadResponse carries raw canvas comments alongside projection rows', () => {
  const canvas = canvasFromReadResponse({
    canvas_id: 'cnv:user:main',
    canvas_name: 'main',
    revision: 4,
    canvas: {
      cards: [
        {
          id: 'O7',
          comments: [{ id: 'comment_2', text: 'comment from full read', actor: 'user' }],
        },
      ],
    },
    projection: {
      schema: 'kdcube.canvas.projection.v1',
      cards_count: 1,
      legend: [
        {
          id: 'O7',
          kind: 'conversation',
          title: 'Membership Cancellation Inquiry',
          logical_path: 'conv:demo/main/abc',
          rect: { x: 20, y: 30, w: 240, h: 120 },
          comments_count: 1,
        },
      ],
    },
  })

  assert.equal(canvas.cards[0].commentsCount, 1)
  assert.equal(canvas.cards[0].comments?.[0]?.text, 'comment from full read')
})
