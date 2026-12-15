// Exercise the shipped ES module offline, with just the host APIs used by the notice.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createContext, SourceTextModule, SyntheticModule } from 'node:vm'

const directiveName = process.argv[2]
const noticeEventName = process.argv[3]

function jsx(type, props) {
  assert.ok(!('dangerouslySetInnerHTML' in props))
  return typeof type === 'function' ? type(props) : { type, props }
}
function atom(initial) {
  let value = initial
  const listeners = new Set()
  return {
    get: () => value,
    set: next => {
      value = next
      for (const listener of [...listeners]) listener(value)
    },
    listen: listener => {
      listeners.add(listener)
      return () => { listeners.delete(listener) }
    }
  }
}
function useValue(target) {
  return target.get()
}
let activeSession = { sessionId: null, storedSessionId: null }
function useComposerSession() {
  return activeSession
}

const source = readFileSync(new URL('../../desktop/plugin.js', import.meta.url), 'utf8')

async function loadPlugin({ withHostState = true, useHostOnEvent = false, withComposerTop = true, initialBusy = {} } = {}) {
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

  const $sessionStates = atom(
    Object.fromEntries(
      Object.entries(initialBusy).map(([id, busy]) => [id, { busy: Boolean(busy), revision: 0 }])
    )
  )
  const $focusedSessionId = atom(null)
  const $focusedStoredSessionId = atom(null)
  const eventHandlers = new Map()
  const unsubscribedEvents = []
  let busyUnsubscribed = false

  function onEvent(type, handler) {
    let handlers = eventHandlers.get(type)
    if (!handlers) {
      handlers = new Set()
      eventHandlers.set(type, handlers)
    }
    handlers.add(handler)
    return () => {
      unsubscribedEvents.push(type)
      handlers.delete(handler)
      if (handlers.size === 0) eventHandlers.delete(type)
    }
  }

  // Matches Hermes apps/desktop/src/sdk/index.ts ($busyBySession = computed($sessionStates, ...)):
  // returns a fresh object on every $sessionStates write, notifying listeners even when busy is unchanged.
  function projectBusyBySession(states) {
    const map = {}
    for (const [id, state] of Object.entries(states || {})) {
      map[id] = Boolean(state && state.busy)
    }
    return map
  }

  const wrappedBusyAtom = {
    get: () => projectBusyBySession($sessionStates.get()),
    set: next => {
      const prev = $sessionStates.get() || {}
      const updated = {}
      for (const [id, busy] of Object.entries(next || {})) {
        updated[id] = { ...(prev[id] || {}), busy: Boolean(busy) }
      }
      $sessionStates.set(updated)
    },
    listen: listener => {
      const off = $sessionStates.listen(states => listener(projectBusyBySession(states)))
      return () => {
        busyUnsubscribed = true
        off()
      }
    }
  }

  function updateSessionState(sid, patch) {
    const prev = $sessionStates.get() || {}
    $sessionStates.set({
      ...prev,
      [sid]: { ...(prev[sid] || {}), ...patch }
    })
  }

  const sdkExports = {
    TRANSCRIPT_DIRECTIVE_AREA: 'fixture.directives',
    ...(withComposerTop ? { COMPOSER_AREAS: { top: 'fixture.composer.top' } } : {}),
    atom,
    useValue,
    useComposerSession,
    host: {
      ...(useHostOnEvent ? { onEvent } : {}),
      ...(withHostState ? {
        state: {
          busyBySession: wrappedBusyAtom,
          focusedSessionId: $focusedSessionId,
          focusedStoredSessionId: $focusedStoredSessionId
        }
      } : {})
    }
  }

  const imports = new Map([
    ['@hermes/plugin-sdk', sdkExports],
    ['react/jsx-runtime', { jsx, jsxs: jsx }]
  ])
  const mod = new SourceTextModule(source, { context })
  await mod.link(name => {
    const exports = imports.get(name)
    assert.ok(exports, 'Unexpected renderer import: ' + name)
    return new SyntheticModule(Object.keys(exports), function () {
      for (const [key, value] of Object.entries(exports)) this.setExport(key, value)
    }, { context })
  })
  await mod.evaluate()

  const contributions = []
  let dispose
  const ctx = {
    register(value) { contributions.push(value) },
    onDispose(callback) { dispose = callback }
  }
  if (!useHostOnEvent) {
    ctx.onEvent = onEvent
  }
  mod.namespace.default.register(ctx)

  function emit(type, event) {
    const handlers = eventHandlers.get(type)
    if (!handlers) return
    for (const handler of [...handlers]) {
      handler(event)
    }
  }

  return {
    styles,
    contributions,
    eventHandlers,
    unsubscribedEvents,
    get busyUnsubscribed() { return busyUnsubscribed },
    $sessionStates,
    updateSessionState,
    $busyBySession: wrappedBusyAtom,
    $focusedSessionId,
    $focusedStoredSessionId,
    emit,
    dispose,
    directive: contributions.find(item => item.area === 'fixture.directives'),
    composerBanner: contributions.find(item => item.area === 'fixture.composer.top')
  }
}

const host = await loadPlugin()
const {
  styles,
  eventHandlers,
  unsubscribedEvents,
  $busyBySession,
  $focusedSessionId,
  $focusedStoredSessionId,
  emit,
  dispose,
  directive,
  composerBanner
} = host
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
const emitNotice = event => emit(noticeEventName, event)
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

// Dismiss hides that session's notice without affecting other sessions,
// and replaying that dismissed turn (with or without `replayed: true`,
// under either stored or runtime alias, or a rotated runtime ID) keeps it gone.
updatedA.props.children.props.children[4].props.onClick()
assert.equal(composerBanner.render(), null)
activeSession = { sessionId: 'runtime-b', storedSessionId: 'stored-b' }
assert.ok(composerBanner.render())

// Switch back to A and replay dismissed turn-1 across stored, runtime, and rotated aliases.
activeSession = { sessionId: 'runtime-a', storedSessionId: 'stored-a' }
assert.equal(composerBanner.render(), null)
emitNotice({
  type: noticeEventName,
  session_id: 'stored-a',
  payload: { primary: 'Preloaded docker-management', detail: '42 ms', hint: '/switchyard wow', turn_id: 'turn-1' }
})
assert.equal(composerBanner.render(), null)
emitNotice({
  type: noticeEventName,
  session_id: 'runtime-a',
  replayed: true,
  payload: { primary: 'Preloaded docker-management', detail: '42 ms', hint: '/switchyard wow', turn_id: 'turn-1' }
})
assert.equal(composerBanner.render(), null)
emit('session.info', {
  type: 'session.info',
  session_id: 'runtime-a-rotated',
  payload: { stored_session_id: 'stored-a', running: false }
})
emitNotice({
  type: noticeEventName,
  session_id: 'runtime-a-rotated',
  payload: { primary: 'Preloaded docker-management', detail: '42 ms', hint: '/switchyard wow', turn_id: 'turn-1' }
})
assert.equal(composerBanner.render(), null)

// A fresh legitimate turn with IDENTICAL content (new turn_id) displays cleanly.
emitNotice({
  type: noticeEventName,
  session_id: 'stored-a',
  admission_id: 'adm-2',
  payload: { primary: 'Preloaded docker-management', detail: '42 ms', hint: '/switchyard wow', turn_id: 'turn-2' }
})
activeSession = { sessionId: 'runtime-a-rotated', storedSessionId: 'stored-a' }
assert.equal(composerBanner.render().props.children.props.children[1].props.children, 'Preloaded docker-management')

// Same-turn `session.info { running: true }` with matching admission_id + busy sync does NOT lose notice.
emit('session.info', {
  type: 'session.info',
  session_id: 'runtime-a-rotated',
  admission_id: 'adm-2',
  payload: { stored_session_id: 'stored-a', running: true }
})
$busyBySession.set({ 'runtime-a-rotated': true })
assert.equal(composerBanner.render().props.children.props.children[1].props.children, 'Preloaded docker-management')

// Turn end (`busy` true -> false, `message.complete`, late `session.info { running: false }`)
// and composer typing/rerenders keep the notice visible.
emit('message.complete', { type: 'message.complete', session_id: 'stored-a', payload: { status: 'complete' } })
$busyBySession.set({ 'runtime-a-rotated': false })
emit('session.info', {
  type: 'session.info',
  session_id: 'runtime-a-rotated',
  payload: { stored_session_id: 'stored-a', running: false }
})
assert.equal(composerBanner.render().props.children.props.children[1].props.children, 'Preloaded docker-management')
// Rerender while typing a draft + switch away and back preserves undismissed/unexpired notice.
assert.equal(composerBanner.render().props.children.props.children[1].props.children, 'Preloaded docker-management')
activeSession = { sessionId: 'runtime-b', storedSessionId: 'stored-b' }
assert.equal(composerBanner.render().props.children.props.children[1].props.children, 'Trimmed 2.4 KB')
activeSession = { sessionId: 'runtime-a-rotated', storedSessionId: 'stored-a' }
assert.equal(composerBanner.render().props.children.props.children[1].props.children, 'Preloaded docker-management')

// Next user message submission (`busyBySession` false -> true on runtime ID) immediately clears
// the notice stored under stored-a, leaves unrelated session B intact, and blocks replays of turn-2.
$focusedSessionId.set('runtime-a-rotated')
$focusedStoredSessionId.set('stored-a')
$busyBySession.set({ 'runtime-a-rotated': true })
assert.equal(composerBanner.render(), null)
// Unrelated session B is completely unaffected.
activeSession = { sessionId: 'runtime-b', storedSessionId: 'stored-b' }
assert.equal(composerBanner.render().props.children.props.children[1].props.children, 'Trimmed 2.4 KB')
// Turn 3 finishes with no Switchyard activity; switching away and back + replaying turn-2 stays gone.
$busyBySession.set({ 'runtime-a-rotated': false })
activeSession = { sessionId: 'runtime-a-rotated', storedSessionId: 'stored-a' }
assert.equal(composerBanner.render(), null)
emitNotice({
  type: noticeEventName,
  session_id: 'stored-a',
  payload: { primary: 'Preloaded docker-management', detail: '42 ms', hint: '/switchyard wow', turn_id: 'turn-2' }
})
assert.equal(composerBanner.render(), null)

// Replayed notice (`replayed: true`) for an unseen turn is ignored on reconnect.
emitNotice({
  type: noticeEventName,
  session_id: 'stored-a',
  replayed: true,
  payload: { primary: 'Preloaded docker-management', detail: '42 ms', hint: '/switchyard wow', turn_id: 'turn-replayed-only' }
})
assert.equal(composerBanner.render(), null)

// Queued follow-up turn while still busy clears prior notice via `message.start`;
// duplicate/replayed `message.start` for the same stream turn does NOT clear an active notice.
emit('message.start', {
  type: 'message.start',
  session_id: 'stored-a',
  admission_id: 'adm-4',
  payload: { turn_id: 'stream-4' }
})
emitNotice({
  type: noticeEventName,
  session_id: 'stored-a',
  admission_id: 'adm-4',
  payload: { primary: 'Preloaded docker-management', detail: '19 ms', hint: '/switchyard wow', turn_id: 'turn-4' }
})
assert.equal(composerBanner.render().props.children.props.children[1].props.children, 'Preloaded docker-management')
// Duplicate or replayed message.start for the same turn leaves turn-4 visible.
emit('message.start', {
  type: 'message.start',
  session_id: 'stored-a',
  admission_id: 'adm-4',
  payload: { turn_id: 'stream-4' }
})
emit('message.start', {
  type: 'message.start',
  session_id: 'stored-a',
  replayed: true,
  payload: { turn_id: 'stream-other' }
})
assert.equal(composerBanner.render().props.children.props.children[1].props.children, 'Preloaded docker-management')
// New queued turn emits a fresh message.start -> clears and retires turn-4.
emit('message.start', {
  type: 'message.start',
  session_id: 'stored-a',
  admission_id: 'adm-5',
  payload: { turn_id: 'stream-5' }
})
assert.equal(composerBanner.render(), null)
emitNotice({
  type: noticeEventName,
  session_id: 'stored-a',
  payload: { primary: 'Preloaded docker-management', detail: '19 ms', hint: '/switchyard wow', turn_id: 'turn-4' }
})
assert.equal(composerBanner.render(), null)

// Out-of-order late duplicate message.start from an older turn (stream-4) does NOT wipe turn-5's notice.
emitNotice({
  type: noticeEventName,
  session_id: 'stored-a',
  admission_id: 'adm-5',
  payload: { primary: 'Preloaded docker-management', detail: '15 ms', hint: '/switchyard wow', turn_id: 'turn-5' }
})
assert.equal(composerBanner.render().props.children.props.children[1].props.children, 'Preloaded docker-management')
emit('message.start', {
  type: 'message.start',
  session_id: 'stored-a',
  admission_id: 'adm-4',
  payload: { turn_id: 'stream-4' }
})
assert.equal(composerBanner.render().props.children.props.children[1].props.children, 'Preloaded docker-management')
composerBanner.render().props.children.props.children[4].props.onClick()
assert.equal(composerBanner.render(), null)

// When turn_id is omitted, seq + replay_epoch fallback still blocks exact redelivery while allowing a new seq.
emitNotice({
  type: noticeEventName,
  session_id: 'stored-a',
  seq: 42,
  replay_epoch: 'ep-1',
  payload: { primary: 'Preloaded docker-management', hint: '/switchyard wow' }
})
assert.equal(composerBanner.render().props.children.props.children[1].props.children, 'Preloaded docker-management')
composerBanner.render().props.children.props.children[4].props.onClick()
assert.equal(composerBanner.render(), null)
emitNotice({
  type: noticeEventName,
  session_id: 'stored-a',
  seq: 42,
  replay_epoch: 'ep-1',
  payload: { primary: 'Preloaded docker-management', hint: '/switchyard wow' }
})
assert.equal(composerBanner.render(), null)
emitNotice({
  type: noticeEventName,
  session_id: 'stored-a',
  seq: 43,
  replay_epoch: 'ep-1',
  payload: { primary: 'Preloaded docker-management', hint: '/switchyard wow' }
})
assert.equal(composerBanner.render().props.children.props.children[1].props.children, 'Preloaded docker-management')
composerBanner.render().props.children.props.children[4].props.onClick()
assert.equal(composerBanner.render(), null)

// Long realistic Hermes Desktop/Web turn_ids (~150 chars sharing a 135-char prefix) must NOT collide.
const longPrefix = `${'s'.repeat(64)}:${'t'.repeat(70)}:`
const longTurn1 = `${longPrefix}aaaa1111`
const longTurn2 = `${longPrefix}bbbb2222`
emitNotice({
  type: noticeEventName,
  session_id: 'stored-a',
  payload: { primary: 'Preloaded docker-management', detail: '11 ms', hint: '/switchyard wow', turn_id: longTurn1 }
})
assert.equal(composerBanner.render().props.children.props.children[1].props.children, 'Preloaded docker-management')
emit('message.start', {
  type: 'message.start',
  session_id: 'stored-a',
  payload: { turn_id: 'stream-long-next' }
})
assert.equal(composerBanner.render(), null)
// Replaying longTurn1 stays suppressed, while fresh longTurn2 with identical prefix+content appears!
emitNotice({
  type: noticeEventName,
  session_id: 'stored-a',
  payload: { primary: 'Preloaded docker-management', detail: '11 ms', hint: '/switchyard wow', turn_id: longTurn1 }
})
assert.equal(composerBanner.render(), null)
emitNotice({
  type: noticeEventName,
  session_id: 'stored-a',
  payload: { primary: 'Preloaded docker-management', detail: '11 ms', hint: '/switchyard wow', turn_id: longTurn2 }
})
assert.equal(composerBanner.render().props.children.props.children[1].props.children, 'Preloaded docker-management')
composerBanner.render().props.children.props.children[4].props.onClick()
assert.equal(composerBanner.render(), null)

// Bounded per-session retired turn history (evicts oldest beyond 32 while keeping recent turns retired).
for (let i = 0; i < 40; i += 1) {
  emitNotice({
    type: noticeEventName,
    session_id: 'stored-a',
    payload: { primary: `Preloaded skill-${i}`, hint: '/switchyard wow', turn_id: `bounded-turn-${i}` }
  })
  emit('message.start', {
    type: 'message.start',
    session_id: 'stored-a',
    payload: { turn_id: `bounded-stream-${i}` }
  })
}
assert.equal(composerBanner.render(), null)
// Most recent retired turn stays blocked.
emitNotice({
  type: noticeEventName,
  session_id: 'stored-a',
  payload: { primary: 'Preloaded skill-39', hint: '/switchyard wow', turn_id: 'bounded-turn-39' }
})
assert.equal(composerBanner.render(), null)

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

// onDispose cleans up styles, unsubscribes from all events and host state, and clears stored notices.
dispose()
assert.equal(styles.size, 0)
assert.equal(eventHandlers.size, 0)
assert.ok(unsubscribedEvents.includes(noticeEventName))
assert.ok(unsubscribedEvents.includes('message.start'))
assert.ok(unsubscribedEvents.includes('message.complete'))
assert.ok(unsubscribedEvents.includes('session.info'))
assert.equal(host.busyUnsubscribed, true)
assert.equal(composerBanner.render(), null)

// Old host fallback 1: host without `host.state.busyBySession` using `sdk.host.onEvent` fallback.
const legacyEventHost = await loadPlugin({ withHostState: false, useHostOnEvent: true })
activeSession = { sessionId: 'legacy-rt', storedSessionId: 'legacy-st' }
legacyEventHost.emit('session.info', {
  type: 'session.info',
  session_id: 'legacy-rt',
  payload: { stored_session_id: 'legacy-st', running: false }
})
legacyEventHost.emit(noticeEventName, {
  type: noticeEventName,
  session_id: 'legacy-st',
  payload: { primary: 'Preloaded docker-management', hint: '/switchyard wow', turn_id: 'legacy-t1' }
})
assert.equal(
  legacyEventHost.composerBanner.render().props.children.props.children[1].props.children,
  'Preloaded docker-management'
)
// Even without payload.turn_id on message.start, a live message.start clears via runtime alias.
legacyEventHost.emit('message.start', { type: 'message.start', session_id: 'legacy-rt', payload: {} })
assert.equal(legacyEventHost.composerBanner.render(), null)
legacyEventHost.emit(noticeEventName, {
  type: noticeEventName,
  session_id: 'legacy-st',
  payload: { primary: 'Preloaded docker-management', hint: '/switchyard wow', turn_id: 'legacy-t1' }
})
assert.equal(legacyEventHost.composerBanner.render(), null)
legacyEventHost.dispose()
assert.equal(legacyEventHost.styles.size, 0)
assert.equal(legacyEventHost.eventHandlers.size, 0)

// Old host fallback 2: host without `COMPOSER_AREAS.top` registers only the transcript directive.
const directiveOnlyHost = await loadPlugin({ withHostState: false, withComposerTop: false })
assert.ok(directiveOnlyHost.directive)
assert.equal(directiveOnlyHost.composerBanner, undefined)
assert.equal(directiveOnlyHost.eventHandlers.size, 0)
directiveOnlyHost.dispose()
assert.equal(directiveOnlyHost.styles.size, 0)

// Initial-busy session at plugin registration preserves Turn 1 notice when another session starts,
// keeps it after Turn 1 finishes, and clears it on Turn 2 submission.
const initialBusyHost = await loadPlugin({ initialBusy: { 'rt-init': true } })
activeSession = { sessionId: 'rt-init', storedSessionId: 'st-init' }
initialBusyHost.$focusedSessionId.set('rt-init')
initialBusyHost.$focusedStoredSessionId.set('st-init')
initialBusyHost.emit(noticeEventName, {
  type: noticeEventName,
  session_id: 'st-init',
  payload: { primary: 'Preloaded docker-management', hint: '/switchyard wow', turn_id: 'init-t1' }
})
assert.equal(
  initialBusyHost.composerBanner.render().props.children.props.children[1].props.children,
  'Preloaded docker-management'
)
initialBusyHost.$busyBySession.set({ 'rt-init': true, 'rt-other': true })
assert.equal(
  initialBusyHost.composerBanner.render().props.children.props.children[1].props.children,
  'Preloaded docker-management'
)
initialBusyHost.$busyBySession.set({ 'rt-init': false, 'rt-other': true })
assert.equal(
  initialBusyHost.composerBanner.render().props.children.props.children[1].props.children,
  'Preloaded docker-management'
)
initialBusyHost.$busyBySession.set({ 'rt-init': true, 'rt-other': true })
assert.equal(initialBusyHost.composerBanner.render(), null)
initialBusyHost.dispose()
assert.equal(initialBusyHost.styles.size, 0)

// Regression 1a: Pinned Hermes two-step `session.info { running: true, revision }`
// (emitGatewayEvent -> updateSessionState(revision) while busy:false -> updateSessionState(busy:true))
// must NOT wipe or retire the live turn's notice, and must allow subsequent same-turn updates.
const twoStepHost = await loadPlugin()
activeSession = { sessionId: 's1', storedSessionId: 's1' }
twoStepHost.updateSessionState('s1', { busy: false, revision: 1, storedSessionId: 's1' })
twoStepHost.emit(noticeEventName, {
  type: noticeEventName,
  session_id: 's1',
  admission_id: 'adm-two-step',
  payload: { primary: 'Preloaded docker-management', detail: '42 ms', hint: '/switchyard wow', turn_id: 'turn-two-step' }
})
assert.equal(
  twoStepHost.composerBanner.render().props.children.props.children[1].props.children,
  'Preloaded docker-management'
)
twoStepHost.emit('session.info', {
  type: 'session.info',
  session_id: 's1',
  admission_id: 'adm-two-step',
  payload: { stored_session_id: 's1', running: true, revision: 2 }
})
// Step 1 of Hermes session-info.ts: revision/usage patch while busy is still false.
twoStepHost.updateSessionState('s1', { revision: 2 })
// Cross-session $sessionStates churn before busy:true lands.
twoStepHost.updateSessionState('s-other', { busy: false, revision: 9 })
// Step 2 of Hermes session-info.ts: busy flips false -> true for the live turn.
twoStepHost.updateSessionState('s1', { busy: true })
assert.equal(
  twoStepHost.composerBanner.render().props.children.props.children[1].props.children,
  'Preloaded docker-management'
)
// Same-turn tool projection update must still apply (turn-two-step was NOT retired).
twoStepHost.emit(noticeEventName, {
  type: noticeEventName,
  session_id: 's1',
  admission_id: 'adm-two-step',
  payload: {
    primary: 'Preloaded docker-management',
    detail: '42 ms · trimmed 1.5 KB (1 tool result)',
    hint: '/switchyard wow',
    turn_id: 'turn-two-step'
  }
})
assert.deepEqual(
  Array.from(twoStepHost.composerBanner.render().props.children.props.children[2].props.children, f => f.props.children),
  ['42 ms', 'trimmed 1.5 KB (1 tool result)']
)
// Turn ends (message.complete + busy: false); next user submit (busy: true) MUST clear & retire turn-two-step.
twoStepHost.emit('message.complete', { type: 'message.complete', session_id: 's1', payload: { status: 'complete' } })
twoStepHost.updateSessionState('s1', { busy: false })
assert.ok(twoStepHost.composerBanner.render())
twoStepHost.updateSessionState('s1', { busy: true })
assert.equal(twoStepHost.composerBanner.render(), null)
twoStepHost.emit(noticeEventName, {
  type: noticeEventName,
  session_id: 's1',
  admission_id: 'adm-two-step',
  payload: { primary: 'Preloaded docker-management', detail: '42 ms', hint: '/switchyard wow', turn_id: 'turn-two-step' }
})
assert.equal(twoStepHost.composerBanner.render(), null)

// Regression 1b: session.activate / session.resume RPC setting busy:true with NO session.info event,
// and legacy tui_gateway session.info { running: true } (no admission_id/execution_generation).
twoStepHost.updateSessionState('s1', { busy: false })
twoStepHost.emit(noticeEventName, {
  type: noticeEventName,
  session_id: 's1',
  payload: { primary: 'Preloaded docker-management', detail: '18 ms', hint: '/switchyard wow', turn_id: 'turn-activate' }
})
twoStepHost.updateSessionState('s1', { busy: true })
assert.equal(
  twoStepHost.composerBanner.render().props.children.props.children[1].props.children,
  'Preloaded docker-management'
)
// Turn finishes via session.info { running: false } + busy: false, then next submit clears.
twoStepHost.emit('session.info', {
  type: 'session.info',
  session_id: 's1',
  payload: { stored_session_id: 's1', running: false }
})
twoStepHost.updateSessionState('s1', { busy: false })
assert.ok(twoStepHost.composerBanner.render())
twoStepHost.updateSessionState('s1', { busy: true })
assert.equal(twoStepHost.composerBanner.render(), null)

// Legacy tui_gateway session.info { running: true } without admission_id/execution_generation.
twoStepHost.updateSessionState('s1', { busy: false })
twoStepHost.emit(noticeEventName, {
  type: noticeEventName,
  session_id: 's1',
  payload: { primary: 'Preloaded docker-management', detail: '14 ms', hint: '/switchyard wow', turn_id: 'turn-legacy-info' }
})
twoStepHost.emit('session.info', {
  type: 'session.info',
  session_id: 's1',
  payload: { stored_session_id: 's1', running: true }
})
twoStepHost.updateSessionState('s1', { revision: 3 })
twoStepHost.updateSessionState('s1', { busy: true })
assert.equal(
  twoStepHost.composerBanner.render().props.children.props.children[1].props.children,
  'Preloaded docker-management'
)
twoStepHost.dispose()
assert.equal(twoStepHost.styles.size, 0)

// Regression 2a: Replayed initial message.start (replayed: true) -> live notice -> non-replayed
// duplicate/catch-up message.start for the SAME turn must NOT wipe or retire the live notice.
const catchUpHost = await loadPlugin()
activeSession = { sessionId: 's1', storedSessionId: 's1' }
catchUpHost.emit('message.start', {
  type: 'message.start',
  session_id: 's1',
  replayed: true,
  admission_id: 'adm-replay-2',
  payload: { turn_id: 'stream-replay-2' }
})
catchUpHost.emit(noticeEventName, {
  type: noticeEventName,
  session_id: 's1',
  admission_id: 'adm-replay-2',
  payload: { primary: 'Preloaded docker-management', detail: '22 ms', hint: '/switchyard wow', turn_id: 'turn-replay-2' }
})
assert.equal(
  catchUpHost.composerBanner.render().props.children.props.children[1].props.children,
  'Preloaded docker-management'
)
catchUpHost.emit('message.start', {
  type: 'message.start',
  session_id: 's1',
  admission_id: 'adm-replay-2',
  payload: { turn_id: 'stream-replay-2' }
})
assert.equal(
  catchUpHost.composerBanner.render().props.children.props.children[1].props.children,
  'Preloaded docker-management'
)

// Regression 2b: Pre-mount / missed initial message.start -> live notice -> catch-up message.start
// with matching admission_id preserves notice, while a genuinely NEW turn's message.start clears it.
catchUpHost.emit(noticeEventName, {
  type: noticeEventName,
  session_id: 's1',
  admission_id: 'adm-mid',
  payload: { primary: 'Preloaded docker-management', detail: '30 ms', hint: '/switchyard wow', turn_id: 'turn-mid' }
})
assert.equal(
  catchUpHost.composerBanner.render().props.children.props.children[1].props.children,
  'Preloaded docker-management'
)
catchUpHost.emit('message.start', {
  type: 'message.start',
  session_id: 's1',
  admission_id: 'adm-mid',
  payload: { turn_id: 'stream-mid-late' }
})
assert.equal(
  catchUpHost.composerBanner.render().props.children.props.children[1].props.children,
  'Preloaded docker-management'
)
// Genuinely new turn's message.start clears and retires turn-mid.
catchUpHost.emit('message.start', {
  type: 'message.start',
  session_id: 's1',
  admission_id: 'adm-next',
  payload: { turn_id: 'stream-next' }
})
assert.equal(catchUpHost.composerBanner.render(), null)
catchUpHost.emit(noticeEventName, {
  type: noticeEventName,
  session_id: 's1',
  admission_id: 'adm-mid',
  payload: { primary: 'Preloaded docker-management', detail: '30 ms', hint: '/switchyard wow', turn_id: 'turn-mid' }
})
assert.equal(catchUpHost.composerBanner.render(), null)
catchUpHost.dispose()
assert.equal(catchUpHost.styles.size, 0)
