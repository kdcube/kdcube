import assert from 'node:assert/strict'
import { readFileSync, readdirSync } from 'node:fs'
import { test } from 'node:test'

const SRC = new URL('../src/', import.meta.url)
const files = readdirSync(SRC, { recursive: true }).map(String).filter((name) => name.endsWith('.tsx'))

// Written text goes through react-markdown, which drops script addresses itself.
const MARKDOWN = new Set(['markdown/MarkdownBlock.tsx', 'chat/ui/components/CanvasRender.tsx'])
const CHECKED = [
  'address', // the result of webAddress()
  'imageUrl', // only behind pictureMayOpenAlone()
  'webAddress(banner.actionUrl, document.baseURI)',
  'url', // CanvasBoard's preview, only behind webAddress()
  'tok', // CanvasBoard's bare address, matched as http(s)
]

test('no link takes an address from outside unchecked', () => {
  let seen = 0
  for (const name of files) {
    if (MARKDOWN.has(name)) continue
    for (const [, value] of readFileSync(new URL(name, SRC), 'utf8').matchAll(/<a\b[^>]*?\shref=\{([^}]*)\}/g)) {
      seen += 1
      assert.ok(CHECKED.includes(value), `${name}: href={${value}}`)
    }
  }
  assert.ok(seen >= 5, `only ${seen} links found`)
})
