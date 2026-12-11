import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import { preferredMenuPresentation } from '../../components-core/dist/chat/index.js'

// The capability picker is ONE component with two presentations: the compact
// popover (quick toggles) and the wide canvas-modal shell where service-card
// prose wraps. These pin the presentation-switch contract at the rig's layer.

const STYLESHEETS = [
  new URL('../examples/standalone/chat-ui.css', import.meta.url),
  new URL(
    '../../../../kdcube_ai_app/apps/chat/sdk/solutions/chat/ui/widget/src/index.css',
    import.meta.url,
  ),
]

const INVENTORY = {
  named_services: [
    { namespace: 'mail', alias: 'named_services' },
    { namespace: 'slack', alias: 'named_services' },
  ],
}

test('spotlight on a namespace entry prefers the expanded view', () => {
  assert.equal(preferredMenuPresentation(['slack'], INVENTORY), 'modal')
  assert.equal(preferredMenuPresentation(['named_services'], INVENTORY), 'modal')
})

test('a short dedicated-tool spotlight stays in the popover', () => {
  assert.equal(preferredMenuPresentation(['slack_tools.search_slack'], INVENTORY), 'popover')
  assert.equal(preferredMenuPresentation([], INVENTORY), 'popover')
  assert.equal(preferredMenuPresentation(undefined, INVENTORY), 'popover')
})

test('a long target list prefers the expanded view', () => {
  assert.equal(preferredMenuPresentation(['a.b', 'a.c', 'a.d', 'a.e'], INVENTORY), 'modal')
})

const SOURCE = readFileSync(
  new URL('../src/chat/ui/features/composer/ComposerMenu.tsx', import.meta.url),
  'utf8',
)

test('one body renders into every shell (shared interaction state)', () => {
  // The body node comes from useCapabilityPickerBody above the shells:
  // popover, in-chat modal, and the served full-page widget.
  const bodyRenders = SOURCE.match(/\{body\}|: body\}/g) ?? []
  assert.equal(bodyRenders.length, 3, 'the same {body} mounts in the popover, the modal, and the page')
  // ...and the confirm picker re-anchors when the presentation switches.
  assert.match(SOURCE, /\[confirmState, presentation\]/)
})

test('expand and collapse affordances are present', () => {
  // Expand is the same conversation picker with the same
  // draft, in the in-chat modal; it never asks the host for another window,
  // which could not hold the draft and opened the Agent Card defaults.
  assert.match(SOURCE, /CanvasExpandButton/)
  const button = SOURCE.slice(SOURCE.indexOf('<CanvasExpandButton'), SOURCE.indexOf('title="Expand"'))
  assert.match(button, /setView\('modal'\)/)
  assert.doesNotMatch(button, /openExpandedOnHost|openCapabilitiesOnHost/)
  assert.doesNotMatch(SOURCE, /'composer-expand'/)
  // A consent banner's spotlight may still open the conversation-scoped
  // scene window; it carries the conversation id.
  assert.match(SOURCE, /openCapabilitiesOnHost/)
  assert.match(SOURCE, /conversation_id: vm\.state\.conversationId \|\| undefined/)
  assert.match(SOURCE, /aria-label="Collapse to menu"/)
  assert.match(SOURCE, /aria-label="Close \(Esc\)"/)
})

for (const sheet of STYLESHEETS) {
  const label = sheet.pathname.split('/').slice(-3).join('/')
  const css = readFileSync(sheet, 'utf8')

  test(`expanded view wraps prose instead of ellipsizing (${label})`, () => {
    const start = css.indexOf('.k-menu-expanded .k-menu-row-sub')
    assert.ok(start >= 0, 'expanded wrap block exists')
    const block = css.slice(start, css.indexOf('}', start))
    assert.match(block, /white-space:\s*normal/)
    assert.match(block, /overflow:\s*visible/)
    assert.match(block, /text-overflow:\s*clip/)
  })

  test(`popover head carries the expand affordance styling (${label})`, () => {
    assert.ok(css.includes('.k-menu-head {'), '.k-menu-head exists')
    assert.ok(css.includes('.k-menu-head-label'), '.k-menu-head-label exists')
  })

  test(`modal body is a readable scrolling column (${label})`, () => {
    const start = css.indexOf('.k-menu-modal-body')
    assert.ok(start >= 0)
    const block = css.slice(start, css.indexOf('}', start))
    assert.match(block, /overflow:\s*auto/)
  })
}

// Third shell: the served capability widget renders the SAME body full-page.
test('the full-page shell reuses the shared picker body', () => {
  assert.match(SOURCE, /export function useCapabilityPickerBody/)
  assert.match(SOURCE, /export function CapabilityPickerPage/)
  // The page presentation drives the hook with active: true.
  const pageStart = SOURCE.indexOf('export function CapabilityPickerPage')
  const pageBlock = SOURCE.slice(pageStart, SOURCE.indexOf('export function ComposerMenu'))
  assert.match(pageBlock, /useCapabilityPickerBody\(/)
  // Active once its scope is known: a served page waiting for its open
  // command loads nothing and shows loading, never the wrong selection.
  assert.match(pageBlock, /active: !scopePending/)
  assert.match(pageBlock, /scopePending \? <div className="k-menu-status" data-scope-pending="true">Loading…<\/div> : body/)
  assert.match(pageBlock, /k-menu-expanded/)
  assert.match(pageBlock, /k-menu-page/)
})

test('the standalone vm reuses the shared selection logic, not a fork', () => {
  const standalone = readFileSync(
    new URL('../src/chat/ui/features/composer/CapabilityPickerStandalone.tsx', import.meta.url),
    'utf8',
  )
  assert.match(standalone, /applySelectionPatch/)
  assert.match(standalone, /mergeSelectionPatches/)
  assert.match(standalone, /useStandaloneCapabilitiesVm/)
})

for (const sheet of STYLESHEETS) {
  const label = sheet.pathname.split('/').slice(-3).join('/')
  const css = readFileSync(sheet, 'utf8')

  test(`full-page shell styles exist with the readable column (${label})`, () => {
    assert.ok(css.includes('.k-menu-page {'), '.k-menu-page exists')
    const start = css.indexOf('.k-menu-page .k-menu-expanded')
    assert.ok(start >= 0, 'page column bounds the expanded body')
    const block = css.slice(start, css.indexOf('}', start))
    assert.match(block, /max-width:\s*920px/)
  })
}

// The design-system stylesheet is PURE CSS by contract: no toolchain
// directives, so any served widget (e.g. `capabilities`) can import it
// without the Tailwind build. The exact regression: an `@import "tailwindcss"`
// inside the shared sheet broke the bundle UI build for consumers that do
// not carry the Tailwind toolchain.
for (const sheet of STYLESHEETS) {
  const label = sheet.pathname.split('/').slice(-3).join('/')
  const css = readFileSync(sheet, 'utf8')

  test(`stylesheet carries no toolchain directives (${label})`, () => {
    assert.doesNotMatch(css, /@import\s+["']tailwindcss["']/)
    assert.doesNotMatch(css, /^@plugin|^@theme|^@source/m)
  })
}

// Open Capabilities from a refusal names the refused operation
// (`<namespace>/<entry key>`): the picker opens that service and highlights
// the operation's row, not only the service card.

test('an operation target opens the readable form and highlights the operation, not the card', async () => {
  const { serviceSpotlightTargets } = await import('../../components-core/dist/chat/index.js')
  assert.equal(preferredMenuPresentation(['mail/object.upsert'], INVENTORY), 'modal')
  const targets = serviceSpotlightTargets(['mail', 'mail/object.upsert', 'slack', 'task/object.action.close', 'x/'])
  assert.deepEqual([...targets.services], ['slack'])
  assert.deepEqual([...targets.entries.get('mail')], ['object.upsert'])
  assert.deepEqual([...targets.entries.get('task')], ['object.action.close'])
  assert.equal(targets.entries.has('x'), false)
})

test('a service card is spotlit when it is named, or when its operation target matches none of its rows', async () => {
  const { serviceCardSpotlit, serviceSpotlightTargets } = await import('../../components-core/dist/chat/index.js')
  const targets = serviceSpotlightTargets(['slack', 'mail/object.upsert', 'bare/object.get'])
  assert.equal(serviceCardSpotlit(targets, { namespace: 'slack' }, []), true)
  assert.equal(serviceCardSpotlit(targets, { namespace: 'chat', alias: 'slack' }, []), true)
  // The operation has its own row: that row is spotlit, not the card.
  assert.equal(serviceCardSpotlit(targets, { namespace: 'mail' }, ['object.get', 'object.upsert']), false)
  // A service with no realm has no rows: the card is the only thing to show.
  assert.equal(serviceCardSpotlit(targets, { namespace: 'bare' }, []), true)
  assert.equal(serviceCardSpotlit(targets, { namespace: 'other' }, ['object.get']), false)
})

test('the services section opens the service and group of a spotlighted operation', () => {
  const menu = readFileSync(new URL('../src/chat/ui/features/composer/ComposerMenu.tsx', import.meta.url), 'utf8')
  const services = menu.slice(menu.indexOf('function ServicesSection'), menu.indexOf('function HelperAgentsSection'))
  assert.match(services, /serviceSpotlightTargets\(spotlight\)/)
  assert.match(services, /spotlight=\{serviceCardSpotlit\(targets, entry, entryKeys\)\}/)
  assert.match(services, /if \(entrySpotlight\(entry\)\) next\[entry\.namespace\] = true/)
  assert.match(services, /spotlightKeys=\{entrySpotlight\(entry\)\}/)
  const group = menu.slice(menu.indexOf('function RealmGroupRow'), menu.indexOf('function ServicesSection'))
  assert.match(group, /const spotlit = group\.keys\.some\(\(key\) => spotlightKeys\?\.has\(key\)\)/)
  assert.match(group, /spotlight=\{Boolean\(spotlightKeys\?\.has\(key\)\)\}/)
})

// An operation the Agent Card does not hold yet is marked "Needs approval",
// and a Save that turned one on opens the Card consent once the save lands.

test('rows the Card does not hold carry the needs-approval tag', () => {
  const menu = readFileSync(new URL('../src/chat/ui/features/composer/ComposerMenu.tsx', import.meta.url), 'utf8')
  const start = menu.indexOf('function MenuRow')
  const row = menu.slice(start, menu.indexOf('\nfunction ', start + 1))
  assert.match(row, /needsApproval \? \(\s*<span\s+className="k-menu-tag k-menu-tag-consent"\s+data-needs-card-approval="true"/)
  // The tag sits in the unlocked branch: a not-permitted row is the administrator's.
  assert.ok(row.indexOf('data-needs-card-approval') > row.indexOf('{locked ? ('))
  const entry = menu.slice(menu.indexOf('function RealmEntryRow'), menu.indexOf('function ServiceCardLine'))
  assert.match(entry, /needsApproval=\{Boolean\(entry\.needs_card_approval\)\}/)
  assert.match(menu, /needsApproval=\{Boolean\(tool\.needs_card_approval\)\}/)
})

test('a Save that turned on an operation the Card lacks opens the Card consent after it lands', () => {
  const menu = readFileSync(new URL('../src/chat/ui/features/composer/ComposerMenu.tsx', import.meta.url), 'utf8')
  const body = menu.slice(menu.indexOf('export function useCapabilityPickerBody'))
  assert.match(body, /if \(!capabilities\.dirty && !capabilities\.saving\) savedDisabledRef\.current = capabilities\.disabled/)
  assert.match(body, /approvalsRef\.current = cardApprovalsTurnedOn\(capabilities\.inventory, savedDisabledRef\.current, capabilities\.disabled\)/)
  assert.match(body, /if \(capabilities\.saveError \|\| !approvals\.length \|\| !vm\.connections\.available\(\)\) return/)
  assert.match(body, /vm\.connections\.open\('capabilities-save', consent\)/)
  assert.match(body, /onClick=\{save\}/)
})
