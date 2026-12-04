import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'

// The board's effect on a new board definition runs for every revision of the same board (each save merges the
// patched board in). It must carry the open card and the trash panel over through boardViewAfterUpdate, never close
// them unconditionally: a save closed the card the person was working in.
const SOURCE = readFileSync(new URL('../src/canvas/CanvasBoard.tsx', import.meta.url), 'utf8')

function boardDefinitionEffect() {
  const end = SOURCE.indexOf('}, [activeCanvas])')
  assert.ok(end > 0, 'the effect on activeCanvas is present')
  return SOURCE.slice(SOURCE.lastIndexOf('useEffect(() => {', end), end)
}

test('a new revision of the same board does not close the open card or the trash panel', () => {
  const effect = boardDefinitionEffect()
  assert.doesNotMatch(effect, /setExpandedCardId\(''\)/)
  assert.doesNotMatch(effect, /setTrashOpen\(false\)/)
  assert.match(effect, /setExpandedCardId\(\(openCardId\) => boardViewAfterUpdate\(/)
  assert.match(effect, /setTrashOpen\(\(trashOpen\) => boardViewAfterUpdate\(/)
})
