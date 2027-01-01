import assert from 'node:assert/strict'
import { readFileSync, readdirSync } from 'node:fs'
import { test } from 'node:test'

const SRC = new URL('../src/', import.meta.url)
const sources = readdirSync(SRC, { recursive: true })
  .map(String)
  .filter((name) => name.endsWith('.tsx'))
  .map((name) => [name, readFileSync(new URL(name, SRC), 'utf8')])

// Shows an installed app's own widget, which needs the page around it.
const OWN_WIDGETS = 'features/chatSidePanel/GenericPanel.tsx'

test('every page shown from its text is closed off from the app', () => {
  let seen = 0
  for (const [name, text] of sources) {
    for (const [frame] of text.matchAll(/<iframe\b[\s\S]*?\/>/g)) {
      if (!frame.includes('srcDoc') || name === OWN_WIDGETS) continue
      seen += 1
      assert.match(frame, /sandbox="allow-scripts"/, name)
    }
  }
  assert.equal(seen, 2)
})

test('a picture is linked only behind the check of its type', () => {
  const [, panel] = sources.find(([name]) => name.endsWith('InlineImageItemsPanel.tsx'))
  assert.match(panel, /picture\.opensAlone \? <a /)
  assert.doesNotMatch(panel, /svg\+xml/)
})
