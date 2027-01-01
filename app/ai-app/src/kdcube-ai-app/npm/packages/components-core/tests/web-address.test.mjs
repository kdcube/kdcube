import assert from 'node:assert/strict'
import { test } from 'node:test'
import { pictureMayOpenAlone, webAddress } from '../dist/chat/index.js'
import { webAddress as canvasWebAddress } from '../dist/canvas/index.js'

const REFUSED = [
  'javascript:alert(1)',
  'JavaScript:alert(1)',
  ' javascript:alert(1)',
  '\njavascript:alert(1)',
  'java\nscript:alert(1)',
  'java\tscript:alert(1)',
  '\u0001javascript:alert(1)',
  'data:text/html,<script>alert(1)</script>',
  'DATA:text/html,x',
  'vbscript:x',
  'blob:https://example.org/1',
  'file:///etc/hosts',
  'conv:fi:turn_1.files/a.html',
  '//host/path',
  '/own/path',
  'plain words',
  '',
  '   ',
  null,
  undefined,
  { url: 'https://example.org' },
]

test('only an address the browser reads as http or https is a link', () => {
  for (const value of REFUSED) assert.equal(webAddress(value), '', JSON.stringify(value))
  assert.equal(webAddress('https://example.org/a?b=1#c'), 'https://example.org/a?b=1#c')
  assert.equal(webAddress(' HTTP://Example.org/a '), 'http://example.org/a')
  assert.equal(canvasWebAddress, webAddress)
})

test('with the page as base, an address of the app itself works and a script address does not', () => {
  const base = 'https://board.example/widgets/chat'
  assert.equal(webAddress('/connections?x=1', base), 'https://board.example/connections?x=1')
  assert.equal(webAddress('//host/path', base), 'https://host/path')
  for (const value of REFUSED.filter((v) => typeof v === 'string' && /script:|^data:/i.test(v))) {
    assert.equal(webAddress(value, base), '', JSON.stringify(value))
  }
})

test('a picture opens in a tab of its own only when it cannot carry a script', () => {
  for (const type of ['image/png', 'image/jpeg', 'image/gif', 'image/webp', 'IMAGE/PNG; x=1']) {
    assert.equal(pictureMayOpenAlone(type), true, type)
  }
  for (const type of ['image/svg+xml', 'IMAGE/SVG+XML; charset=utf-8', 'text/html', 'application/octet-stream', '', null, undefined]) {
    assert.equal(pictureMayOpenAlone(type), false, String(type))
  }
})
