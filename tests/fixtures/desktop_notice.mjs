// Exercise the shipped ES module offline, with just the host APIs used by the notice.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createContext, SourceTextModule, SyntheticModule } from 'node:vm'

const directiveName = process.argv[2]
const noticeEventName = process.argv[3]

const styles = new Map()
const head = {
  appendChild(el) { el.parentNode = head; styles.set(el.id, el) },
  removeChild(el) { styles.delete(el.id); el.parentNode = null }
}
const context = createContext({
  document: {
    head,
    createElement: tag => ({ tag }),
    getElementById: id => styles.get(id)
  }
})
function jsx(type, props) {
  assert.ok(!('dangerouslySetInnerHTML' in props))
  return typeof type === 'function' ? type(props) : { type, props }
}
function atom(initial) {
  let value = initial
  return {
    get: () => value,
    set: next => { value = next }
  }
}
function useValue(target) {
  return target.get()
}
let activeSession = { sessionId: null, storedSessionId: null }
function useComposerSession() {
  return activeSession
}

const imports = new Map([
  ['@hermes/plugin-sdk', {
    TRANSCRIPT_DIRECTIVE_AREA: 'fixture.directives',
    COMPOSER_AREAS: { top: 'fixture.composer.top' },
    atom,
    useValue,
    useComposerSession
  }],
  ['react/jsx-runtime', { jsx, jsxs: jsx }]
])
const source = readFileSync(new URL('../../desktop/plugin.js', import.meta.url), 'utf8')
const plugin = new SourceTextModule(source, { context })
await plugin.link(name => {
  const exports = imports.get(name)
  assert.ok(exports, 'Unexpected renderer import: ' + name)
  return new SyntheticModule(Object.keys(exports), function () {
    for (const [key, value] of Object.entries(exports)) this.setExport(key, value)
  }, { context })
})
await plugin.evaluate()

const contributions = []
const eventHandlers = new Map()
let unsubscribed = false
let dispose
plugin.namespace.default.register({
  register(value) { contributions.push(value) },
  onEvent(type, handler) {
    eventHandlers.set(type, handler)
    return () => {
      unsubscribed = true
      eventHandlers.delete(type)
    }
  },
  onDispose(callback) { dispose = callback }
})

const directive = contributions.find(item => item.area === 'fixture.directives')
const composerBanner = contributions.find(item => item.area === 'fixture.composer.top')
assert.ok(directive)
assert.ok(composerBanner)
assert.equal(directive.data.name, directiveName)
assert.ok(eventHandlers.has(noticeEventName))

assert.equal(styles.size, 1)
const [style] = styles.values()
assert.equal(style.tag, 'style')
assert.match(style.textContent, /@container sy-notice/)
assert.match(style.textContent, /\.sy-notice-dismiss/)
assert.match(style.textContent, /prefers-reduced-motion: reduce/)
assert.match(style.textContent, /forced-colors: active/)

// Historical transcript directive keeps source === '' spoofing protection and no dismiss button.
const { render } = directive.data
const attrs = { primary: '  Preloaded\nfixture ', detail: ' 12 ms · 5 KB\x7f ', hint: '/switchyard wow' }
const prose = '::switchyard-notice{primary="unverified"}'
assert.equal(render({ attrs }), null)
assert.equal(render({ attrs, source: null }), null)
assert.equal(render({ attrs, source: prose }), prose)
assert.equal(render({ attrs: { primary: 42 }, source: '' }), null)
const row = render({ attrs, source: '' })
assert.equal(row.props.role, 'status')
assert.equal(row.props['aria-label'], 'Switchyard: Preloaded fixture · 12 ms · 5 KB')
const [, primary, detail, hint] = row.props.children.props.children
assert.equal(primary.props.children, 'Preloaded fixture')
assert.deepEqual(Array.from(detail.props.children, fact => fact.props.children), ['12 ms', '5 KB'])
assert.equal(hint.props.children, attrs.hint)

// Live composer banner renders out-of-band session events cleanly per session.
const emitNotice = eventHandlers.get(noticeEventName)
assert.equal(composerBanner.render(), null)

// Empty, missing-session, and malformed payloads are ignored.
for (const bad of [
  null,
  {},
  { session_id: 'stored-a' },
  { session_id: 'stored-a', payload: {} },
  { session_id: 'stored-a', payload: { primary: '  \x07 ', detail: '' } },
  { payload: { primary: 'Preloaded docker-management' } }
]) {
  emitNotice(bad)
}
activeSession = { sessionId: 'runtime-a', storedSessionId: 'stored-a' }
assert.equal(composerBanner.render(), null)

// Stored session ID match + sanitization.
emitNotice({
  type: noticeEventName,
  session_id: 'stored-a',
  payload: {
    primary: '  Preloaded\ndocker-management ',
    detail: ` 42 ms · ${'x'.repeat(400)} `,
    hint: '/switchyard\twow',
    turn_id: 'turn-1'
  }
})
const bannerA = composerBanner.render()
assert.equal(bannerA.props.role, 'status')
const [, bannerPrimaryA, bannerDetailA, bannerHintA, dismissBtnA] = bannerA.props.children.props.children
assert.equal(bannerPrimaryA.props.children, 'Preloaded docker-management')
assert.equal(bannerDetailA.props.children.length, 2)
assert.equal(bannerDetailA.props.children[0].props.children, '42 ms')
assert.equal(bannerDetailA.props.children[1].props.children.length, 320 - '42 ms · '.length)
assert.equal(bannerHintA.props.children, '/switchyard wow')
assert.equal(dismissBtnA.type, 'button')
assert.equal(dismissBtnA.props.className, 'sy-notice-dismiss')

// Runtime session ID match + session isolation.
emitNotice({
  type: noticeEventName,
  session_id: 'runtime-b',
  payload: { primary: 'Trimmed 2.4 KB', detail: '1 tool result', hint: '/switchyard wow', turn_id: 'turn-1' }
})
activeSession = { sessionId: 'runtime-b', storedSessionId: 'stored-b' }
const bannerB = composerBanner.render()
assert.equal(bannerB.props.children.props.children[1].props.children, 'Trimmed 2.4 KB')

activeSession = { sessionId: 'runtime-c', storedSessionId: 'stored-c' }
assert.equal(composerBanner.render(), null)

// In-place replacement updates existing session notice.
emitNotice({
  type: noticeEventName,
  session_id: 'stored-a',
  payload: {
    primary: 'Preloaded docker-management',
    detail: '42 ms · trimmed 1.5 KB (1 tool result)',
    hint: '/switchyard wow',
    turn_id: 'turn-1'
  }
})
activeSession = { sessionId: 'runtime-a', storedSessionId: 'stored-a' }
const updatedA = composerBanner.render()
assert.deepEqual(
  Array.from(updatedA.props.children.props.children[2].props.children, fact => fact.props.children),
  ['42 ms', 'trimmed 1.5 KB (1 tool result)']
)

// Dismiss hides that session's notice without affecting other sessions.
updatedA.props.children.props.children[4].props.onClick()
assert.equal(composerBanner.render(), null)
activeSession = { sessionId: 'runtime-b', storedSessionId: 'stored-b' }
assert.ok(composerBanner.render())

// 128-session LRU eviction cap (touch runtime-b so it stays live while sess-0..sess-1 evict).
for (let i = 0; i < 127; i += 1) {
  emitNotice({
    type: noticeEventName,
    session_id: `sess-${i}`,
    payload: { primary: `Trimmed ${i} B`, hint: '/switchyard wow', turn_id: 't1' }
  })
}
// Refresh runtime-b as MRU, then add 2 more so sess-0 and sess-1 evict while runtime-b stays.
emitNotice({
  type: noticeEventName,
  session_id: 'runtime-b',
  payload: { primary: 'Trimmed 99 B', hint: '/switchyard wow', turn_id: 't2' }
})
for (let i = 127; i < 129; i += 1) {
  emitNotice({
    type: noticeEventName,
    session_id: `sess-${i}`,
    payload: { primary: `Trimmed ${i} B`, hint: '/switchyard wow', turn_id: 't1' }
  })
}
activeSession = { sessionId: 'sess-0', storedSessionId: 'sess-0' }
assert.equal(composerBanner.render(), null)
activeSession = { sessionId: 'sess-1', storedSessionId: 'sess-1' }
assert.equal(composerBanner.render(), null)
activeSession = { sessionId: 'runtime-b', storedSessionId: 'stored-b' }
assert.equal(composerBanner.render().props.children.props.children[1].props.children, 'Trimmed 99 B')
activeSession = { sessionId: 'sess-128', storedSessionId: 'sess-128' }
assert.equal(composerBanner.render().props.children.props.children[1].props.children, 'Trimmed 128 B')

// onDispose cleans up styles, unsubscribes from events, and clears stored notices.
dispose()
assert.equal(styles.size, 0)
assert.equal(unsubscribed, true)
assert.equal(composerBanner.render(), null)
