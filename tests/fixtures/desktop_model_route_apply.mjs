// Exercise the opt-in Desktop approved-model recommendation banner and session-only
// apply flow offline against synthetic @hermes/plugin-sdk and gateway contracts.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createContext, SourceTextModule, SyntheticModule } from 'node:vm'

const NOTICE_EVENT = 'plugin.hermes-switchyard.notice'
const MODEL_ROUTE_EVENT = 'plugin.hermes-switchyard.model_route_recommendation'
const AUTHORIZE_RPC = 'plugin.hermes-switchyard.model_route.authorize_apply'
const DISMISS_RPC = 'plugin.hermes-switchyard.model_route.dismiss'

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

function plain(value) {
  return JSON.parse(JSON.stringify(value))
}

function findElements(node, predicate, out = []) {
  if (!node || typeof node !== 'object') return out
  if (Array.isArray(node)) {
    for (const child of node) findElements(child, predicate, out)
    return out
  }
  if (predicate(node)) out.push(node)
  if (node.props && node.props.children !== undefined) {
    findElements(node.props.children, predicate, out)
  }
  return out
}

const source = readFileSync(new URL('../../desktop/plugin.js', import.meta.url), 'utf8')

async function loadPlugin({
  withRequest = true,
  withConfirm = true,
  withProfileRouting = true,
  withFocusedOwner = true,
  withComposerTop = true,
  initialProfile = 'default',
  initialConnectionId = 'local',
  initialModel = 'claude-haiku-4-5',
  requestHandler = null,
  requestProfileHandler = null,
  profileRoutesHandler = null,
  confirmDecision = true
} = {}) {
  const styles = new Map()
  const head = {
    appendChild(el) { el.parentNode = head; styles.set(el.id, el) },
    removeChild(el) { styles.delete(el.id); el.parentNode = null }
  }
  const scheduledTimers = new Set()
  const context = createContext({
    document: {
      head,
      createElement: tag => ({ tag }),
      getElementById: id => styles.get(id)
    },
    setTimeout: (fn, ms) => {
      const id = setTimeout(() => {
        scheduledTimers.delete(id)
        fn()
      }, ms)
      scheduledTimers.add(id)
      return id
    },
    clearTimeout: id => {
      scheduledTimers.delete(id)
      clearTimeout(id)
    }
  })

  const $busyBySession = atom({})
  const $focusedSessionId = atom(null)
  const $focusedStoredSessionId = atom(null)
  const $focusedSessionOwner = atom({ connectionId: initialConnectionId, profile: initialProfile })
  const $profile = atom(initialProfile)
  const $connectionId = atom(initialConnectionId)
  const $model = atom(initialModel)

  const eventHandlers = new Map()
  const unsubscribedEvents = []
  const rpcCalls = []
  const profileRpcCalls = []
  const notifications = []
  const errorNotifications = []
  const confirmCalls = []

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

  async function defaultRequest(method, params) {
    rpcCalls.push({ method, params })
    if (typeof requestHandler === 'function') {
      return await requestHandler(method, params)
    }
    if (method === AUTHORIZE_RPC) {
      return {
        ok: true,
        authorized: true,
        offer_id: params.offer_id,
        model: params.model,
        provider: params.provider,
        registry_version: params.registry_version,
        scope: 'session',
        config_set_value: `${params.model} --provider ${params.provider} --session`
      }
    }
    if (method === 'config.set') {
      return { key: 'model', value: params.value, scope: 'session', confirm_required: false }
    }
    if (method === DISMISS_RPC) {
      return { ok: true, dismissed: true, outcome: params.outcome }
    }
    throw new Error(`Unexpected RPC: ${method}`)
  }

  async function defaultRequestProfile(route, method, params, timeoutMs, options) {
    profileRpcCalls.push({ route, method, params, timeoutMs, options })
    if (typeof requestProfileHandler === 'function') {
      return await requestProfileHandler(route, method, params, timeoutMs, options)
    }
    return await defaultRequest(method, params)
  }

  // Mirrors apps/desktop/src/lib/guarded-model-switch.ts behavior.
  async function surfaceModelSwitchConfirm(options) {
    confirmCalls.push(options)
    const accepted = typeof confirmDecision === 'function' ? await confirmDecision(options) : Boolean(confirmDecision)
    if (!accepted) {
      return false
    }
    if (typeof options.isStale === 'function' && options.isStale()) {
      notifications.push({ kind: 'info', message: 'Stale model switch prompt ignored.' })
      return false
    }
    try {
      const result = await options.requestConfirmed()
      if (result && result.confirm_required) {
        throw new Error(result.confirm_message || options.failureMessage)
      }
      if (typeof options.finish === 'function') {
        options.finish(result)
      }
      return true
    } catch (err) {
      errorNotifications.push({ err, fallback: options.failureMessage })
      return false
    }
  }

  const hostObj = {
    state: {
      busyBySession: $busyBySession,
      focusedSessionId: $focusedSessionId,
      focusedStoredSessionId: $focusedStoredSessionId,
      ...(withFocusedOwner ? { focusedSessionOwner: $focusedSessionOwner } : {}),
      profile: $profile,
      connectionId: $connectionId,
      model: $model
    },
    notify: payload => notifications.push(payload),
    notifyError: (err, fallback) => errorNotifications.push({ err, fallback }),
    ...(withRequest ? { request: defaultRequest } : {}),
    ...(withProfileRouting ? {
      profileRoutes: async () => (typeof profileRoutesHandler === 'function' ? await profileRoutesHandler() : []),
      requestProfile: defaultRequestProfile
    } : {})
  }

  const sdkExports = {
    TRANSCRIPT_DIRECTIVE_AREA: 'fixture.directives',
    ...(withComposerTop ? { COMPOSER_AREAS: { top: 'fixture.composer.top' } } : {}),
    atom,
    useValue,
    useComposerSession,
    host: hostObj,
    ...(withConfirm ? { surfaceModelSwitchConfirm } : {})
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
  const ctxTimers = new Set()
  const ctx = {
    register(value) { contributions.push(value) },
    onDispose(callback) { dispose = callback },
    onEvent,
    setTimeout(fn, ms) {
      const id = setTimeout(() => {
        ctxTimers.delete(id)
        fn()
      }, ms)
      ctxTimers.add(id)
      return () => {
        ctxTimers.delete(id)
        clearTimeout(id)
      }
    }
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
    rpcCalls,
    profileRpcCalls,
    notifications,
    errorNotifications,
    confirmCalls,
    scheduledTimers,
    ctxTimers,
    $busyBySession,
    $focusedSessionId,
    $focusedStoredSessionId,
    $focusedSessionOwner,
    $profile,
    $connectionId,
    $model,
    emit,
    dispose,
    directive: contributions.find(item => item.area === 'fixture.directives'),
    noticeBanner: contributions.find(item => item.id === 'switchyard-composer-notice'),
    routeBanner: contributions.find(item => item.id === 'switchyard-model-route-recommendation')
  }
}

function futureIso(offsetMs = 300_000) {
  return new Date(Date.now() + offsetMs).toISOString()
}

function makeOfferEvent(overrides = {}) {
  const payloadOverrides = overrides.payload || {}
  const event = {
    type: MODEL_ROUTE_EVENT,
    session_id: 'sess-a',
    profile: 'default',
    connectionId: 'local',
    payload: {
      action: 'offer',
      offer_id: 'offer_valid_nonce_1234567890',
      session_id: 'sess-a',
      profile: 'default',
      candidate_id: 'routine-worker',
      model: 'gpt-5.6-luna-900k',
      provider: 'openai-codex',
      registry_version: '2026-12',
      issued_at: new Date().toISOString(),
      expires_at: futureIso(),
      scope: 'session',
      ...payloadOverrides
    },
    ...overrides
  }
  if (overrides.payload) {
    event.payload = {
      action: 'offer',
      offer_id: 'offer_valid_nonce_1234567890',
      session_id: 'sess-a',
      profile: 'default',
      candidate_id: 'routine-worker',
      model: 'gpt-5.6-luna-900k',
      provider: 'openai-codex',
      registry_version: '2026-12',
      issued_at: new Date().toISOString(),
      expires_at: futureIso(),
      scope: 'session',
      ...overrides.payload
    }
  }
  return event
}

// ---------------------------------------------------------------------------
// 1. Separate UI from inline preload expiry + zero implicit model changes
// ---------------------------------------------------------------------------
{
  const host = await loadPlugin()
  assert.ok(host.noticeBanner)
  assert.ok(host.routeBanner)
  assert.ok(host.eventHandlers.has(MODEL_ROUTE_EVENT))

  activeSession = { sessionId: 'sess-a', storedSessionId: 'sess-a' }
  host.$focusedSessionId.set('sess-a')
  host.$focusedStoredSessionId.set('sess-a')
  assert.equal(host.routeBanner.render(), null)

  // Emit both an inline preload notice and an approved model recommendation.
  host.emit(NOTICE_EVENT, {
    type: NOTICE_EVENT,
    session_id: 'sess-a',
    payload: { primary: 'Preloaded docker-management', detail: '20 ms', hint: '/switchyard wow', turn_id: 't-1' }
  })
  host.emit(MODEL_ROUTE_EVENT, makeOfferEvent({
    payload: { note: 'Warm cache advisory preserved' }
  }))

  // No implicit RPCs on event ingest or render!
  assert.equal(host.rpcCalls.length, 0)
  const renderedNotice = host.noticeBanner.render()
  const renderedRoute = host.routeBanner.render()
  assert.ok(renderedNotice)
  assert.ok(renderedRoute)
  assert.equal(renderedRoute.props.role, 'region')

  const applyButtons = findElements(renderedRoute, el => el.type === 'button' && el.props.className === 'sy-route-apply')
  assert.equal(applyButtons.length, 1)
  assert.equal(applyButtons[0].props.children, 'Switch for this session')

  // Inline preload expiry (turn end -> next user message submit) clears noticeBanner
  // while leaving the separate model recommendation banner intact.
  host.emit('message.complete', { type: 'message.complete', session_id: 'sess-a', payload: {} })
  host.$busyBySession.set({ 'sess-a': false })
  host.$busyBySession.set({ 'sess-a': true })
  host.emit('message.start', { type: 'message.start', session_id: 'sess-a', payload: { turn_id: 't-2' } })
  assert.equal(host.noticeBanner.render(), null)
  assert.ok(host.routeBanner.render())
  assert.equal(host.rpcCalls.length, 0)

  // Transcript directive (assistant text / historical card) NEVER renders an apply action.
  const prose = '::switchyard-notice{primary="Switch to evil-model"}'
  assert.equal(host.directive.data.render({ attrs: { primary: 'x' }, source: prose }), prose)
  const systemDirective = host.directive.data.render({ attrs: { primary: 'Preloaded skill' }, source: '' })
  assert.equal(findElements(systemDirective, el => el.props && el.props.className === 'sy-route-apply').length, 0)

  // Deliberate click applies session-only switch via authorize_apply -> config.set --session -> dismiss.
  const applied = await applyButtons[0].props.onClick()
  assert.equal(applied, true)
  assert.equal(host.rpcCalls.length, 3)
  assert.equal(host.rpcCalls[0].method, AUTHORIZE_RPC)
  assert.deepEqual(plain(host.rpcCalls[0].params), {
    session_id: 'sess-a',
    offer_id: 'offer_valid_nonce_1234567890',
    model: 'gpt-5.6-luna-900k',
    provider: 'openai-codex',
    registry_version: '2026-12'
  })
  assert.equal(host.rpcCalls[1].method, 'config.set')
  assert.deepEqual(plain(host.rpcCalls[1].params), {
    session_id: 'sess-a',
    key: 'model',
    value: 'gpt-5.6-luna-900k --provider openai-codex --session'
  })
  assert.equal('scope' in host.rpcCalls[1].params, false)
  assert.equal('confirm_expensive_model' in host.rpcCalls[1].params, false)
  assert.equal(host.rpcCalls[2].method, DISMISS_RPC)
  assert.equal(host.rpcCalls[2].params.outcome, 'applied')
  assert.equal(host.routeBanner.render(), null)
  assert.match(host.notifications[0].message, /Switched this session to gpt-5\.6-luna-900k \(openai-codex\)/)

  // Replaying the already-applied offer_id (even without replayed: true) stays suppressed.
  host.emit(MODEL_ROUTE_EVENT, makeOfferEvent())
  assert.equal(host.routeBanner.render(), null)

  host.dispose()
  assert.equal(host.styles.size, 0)
  assert.equal(host.eventHandlers.size, 0)
  assert.equal(host.ctxTimers.size, 0)
  assert.ok(host.unsubscribedEvents.includes(MODEL_ROUTE_EVENT))
}

// ---------------------------------------------------------------------------
// 2. Deferred switch while busy reports queued-for-next-turn honestly
// ---------------------------------------------------------------------------
{
  const host = await loadPlugin({
    requestHandler: async (method, params) => {
      if (method === AUTHORIZE_RPC) {
        return {
          ok: true,
          authorized: true,
          offer_id: params.offer_id,
          model: params.model,
          provider: params.provider,
          registry_version: params.registry_version,
          scope: 'session',
          config_set_value: `${params.model} --provider ${params.provider} --session`
        }
      }
      if (method === 'config.set') {
        return { key: 'model', value: params.model, deferred: true, scope: 'session' }
      }
      if (method === DISMISS_RPC) {
        return { ok: true, dismissed: true, outcome: params.outcome }
      }
      throw new Error(method)
    }
  })
  activeSession = { sessionId: 'sess-busy', storedSessionId: 'sess-busy' }
  host.$focusedSessionId.set('sess-busy')
  host.$focusedStoredSessionId.set('sess-busy')
  host.emit(MODEL_ROUTE_EVENT, makeOfferEvent({
    session_id: 'sess-busy',
    payload: { offer_id: 'offer_deferred_nonce_123456', session_id: 'sess-busy' }
  }))
  const [btn] = findElements(host.routeBanner.render(), el => el.props && el.props.className === 'sy-route-apply')
  assert.equal(await btn.props.onClick(), true)
  assert.match(host.notifications[0].message, /Queued session model switch.*for the next turn/)
  assert.equal(host.routeBanner.render(), null)
  host.dispose()
}

// ---------------------------------------------------------------------------
// 3. Native expensive-model confirmation: decline, confirm, stale, revoked, unsupported
// ---------------------------------------------------------------------------
{
  // 3a. Declined in native ConfirmDialog -> never resends confirm_expensive_model
  const hostDecline = await loadPlugin({
    confirmDecision: false,
    requestHandler: async (method, params) => {
      if (method === AUTHORIZE_RPC) {
        return {
          ok: true,
          authorized: true,
          offer_id: params.offer_id,
          model: params.model,
          provider: params.provider,
          registry_version: params.registry_version,
          scope: 'session',
          config_set_value: `${params.model} --provider ${params.provider} --session`
        }
      }
      if (method === 'config.set') {
        assert.equal(params.confirm_expensive_model, undefined)
        return { confirm_required: true, confirm_message: 'Large context or expensive model switch.' }
      }
      throw new Error(method)
    }
  })
  activeSession = { sessionId: 'sess-c1', storedSessionId: 'sess-c1' }
  hostDecline.$focusedSessionId.set('sess-c1')
  hostDecline.$focusedStoredSessionId.set('sess-c1')
  hostDecline.emit(MODEL_ROUTE_EVENT, makeOfferEvent({
    session_id: 'sess-c1',
    payload: { offer_id: 'offer_confirm_decline_1234', session_id: 'sess-c1', model: 'opus-expensive' }
  }))
  const [btn] = findElements(hostDecline.routeBanner.render(), el => el.props && el.props.className === 'sy-route-apply')
  assert.equal(await btn.props.onClick(), false)
  assert.equal(hostDecline.confirmCalls.length, 1)
  assert.equal(hostDecline.confirmCalls[0].model, 'opus-expensive')
  assert.equal(hostDecline.rpcCalls.filter(c => c.method === 'config.set').length, 1)
  assert.equal(hostDecline.notifications.length, 0)
  // Banner stays visible and ready (not stuck in Applying...) so user can dismiss or retry.
  assert.ok(hostDecline.routeBanner.render())
  hostDecline.dispose()

  // 3b. Confirmed in native ConfirmDialog -> re-checks authorize_apply then resends confirm_expensive_model: true
  const hostConfirm = await loadPlugin({
    confirmDecision: true,
    requestHandler: async (method, params) => {
      if (method === AUTHORIZE_RPC) {
        return {
          ok: true,
          authorized: true,
          offer_id: params.offer_id,
          model: params.model,
          provider: params.provider,
          registry_version: params.registry_version,
          scope: 'session',
          config_set_value: `${params.model} --provider ${params.provider} --session`
        }
      }
      if (method === 'config.set') {
        if (!params.confirm_expensive_model) {
          return { confirm_required: true, confirm_message: 'Expensive model warning.' }
        }
        return { key: 'model', value: params.value, scope: 'session', confirm_required: false }
      }
      if (method === DISMISS_RPC) {
        return { ok: true, dismissed: true, outcome: params.outcome }
      }
      throw new Error(method)
    }
  })
  activeSession = { sessionId: 'sess-c2', storedSessionId: 'sess-c2' }
  hostConfirm.$focusedSessionId.set('sess-c2')
  hostConfirm.$focusedStoredSessionId.set('sess-c2')
  hostConfirm.emit(MODEL_ROUTE_EVENT, makeOfferEvent({
    session_id: 'sess-c2',
    payload: { offer_id: 'offer_confirm_accept_12345', session_id: 'sess-c2', model: 'opus-expensive' }
  }))
  const [btn2] = findElements(hostConfirm.routeBanner.render(), el => el.props && el.props.className === 'sy-route-apply')
  assert.equal(await btn2.props.onClick(), true)
  const methods = hostConfirm.rpcCalls.map(c => c.method)
  assert.deepEqual(methods, [AUTHORIZE_RPC, 'config.set', AUTHORIZE_RPC, 'config.set', DISMISS_RPC])
  assert.equal(hostConfirm.rpcCalls[1].params.confirm_expensive_model, undefined)
  assert.equal(hostConfirm.rpcCalls[3].params.confirm_expensive_model, true)
  assert.equal(hostConfirm.rpcCalls[3].params.value, 'opus-expensive --provider openai-codex --session')
  assert.equal(hostConfirm.routeBanner.render(), null)
  hostConfirm.dispose()

  // 3c. Revoked on backend while ConfirmDialog is open -> never resends confirm_expensive_model: true
  let authCalls = 0
  const hostRevoked = await loadPlugin({
    confirmDecision: true,
    requestHandler: async (method, params) => {
      if (method === AUTHORIZE_RPC) {
        authCalls += 1
        if (authCalls === 1) {
          return {
            ok: true,
            authorized: true,
            offer_id: params.offer_id,
            model: params.model,
            provider: params.provider,
            registry_version: params.registry_version,
            scope: 'session',
            config_set_value: `${params.model} --provider ${params.provider} --session`
          }
        }
        return { ok: false, authorized: false, reason: 'approval_revoked', clear: true }
      }
      if (method === 'config.set') {
        assert.equal(params.confirm_expensive_model, undefined, 'Must not resend confirmed switch after revocation')
        return { confirm_required: true, confirm_message: 'Expensive model warning.' }
      }
      throw new Error(method)
    }
  })
  activeSession = { sessionId: 'sess-c3', storedSessionId: 'sess-c3' }
  hostRevoked.$focusedSessionId.set('sess-c3')
  hostRevoked.$focusedStoredSessionId.set('sess-c3')
  hostRevoked.emit(MODEL_ROUTE_EVENT, makeOfferEvent({
    session_id: 'sess-c3',
    payload: { offer_id: 'offer_confirm_revoked_1234', session_id: 'sess-c3', model: 'opus-expensive' }
  }))
  const [btn3] = findElements(hostRevoked.routeBanner.render(), el => el.props && el.props.className === 'sy-route-apply')
  assert.equal(await btn3.props.onClick(), false)
  assert.equal(hostRevoked.rpcCalls.filter(c => c.method === 'config.set').length, 1)
  assert.equal(hostRevoked.routeBanner.render(), null)
  assert.equal(hostRevoked.errorNotifications.length, 1)
  hostRevoked.dispose()

  // 3d. Session/model moves on while ConfirmDialog is open -> isStale aborts without resending
  const hostStale = await loadPlugin({
    confirmDecision: async () => {
      // Simulate user switching model elsewhere while ConfirmDialog is open.
      hostStale.$model.set('some-other-model')
      return true
    },
    requestHandler: async (method, params) => {
      if (method === AUTHORIZE_RPC) {
        return {
          ok: true,
          authorized: true,
          offer_id: params.offer_id,
          model: params.model,
          provider: params.provider,
          registry_version: params.registry_version,
          scope: 'session',
          config_set_value: `${params.model} --provider ${params.provider} --session`
        }
      }
      if (method === 'config.set') {
        assert.equal(params.confirm_expensive_model, undefined)
        return { confirm_required: true, confirm_message: 'Expensive model warning.' }
      }
      throw new Error(method)
    }
  })
  activeSession = { sessionId: 'sess-c4', storedSessionId: 'sess-c4' }
  hostStale.$focusedSessionId.set('sess-c4')
  hostStale.$focusedStoredSessionId.set('sess-c4')
  hostStale.emit(MODEL_ROUTE_EVENT, makeOfferEvent({
    session_id: 'sess-c4',
    payload: { offer_id: 'offer_confirm_stale_123456', session_id: 'sess-c4', model: 'opus-expensive' }
  }))
  const [btn4] = findElements(hostStale.routeBanner.render(), el => el.props && el.props.className === 'sy-route-apply')
  assert.equal(await btn4.props.onClick(), false)
  assert.equal(hostStale.rpcCalls.filter(c => c.method === 'config.set').length, 1)
  hostStale.dispose()

  // 3e. Older Desktop host lacking surfaceModelSwitchConfirm -> fails closed on confirm_required!
  const hostNoConfirm = await loadPlugin({
    withConfirm: false,
    requestHandler: async (method, params) => {
      if (method === AUTHORIZE_RPC) {
        return {
          ok: true,
          authorized: true,
          offer_id: params.offer_id,
          model: params.model,
          provider: params.provider,
          registry_version: params.registry_version,
          scope: 'session',
          config_set_value: `${params.model} --provider ${params.provider} --session`
        }
      }
      if (method === 'config.set') {
        assert.equal(params.confirm_expensive_model, undefined)
        return { confirm_required: true, confirm_message: 'Expensive model warning.' }
      }
      throw new Error(method)
    }
  })
  activeSession = { sessionId: 'sess-c5', storedSessionId: 'sess-c5' }
  hostNoConfirm.$focusedSessionId.set('sess-c5')
  hostNoConfirm.$focusedStoredSessionId.set('sess-c5')
  hostNoConfirm.emit(MODEL_ROUTE_EVENT, makeOfferEvent({
    session_id: 'sess-c5',
    payload: { offer_id: 'offer_noconfirm_host_12345', session_id: 'sess-c5', model: 'opus-expensive' }
  }))
  const [btn5] = findElements(hostNoConfirm.routeBanner.render(), el => el.props && el.props.className === 'sy-route-apply')
  assert.equal(await btn5.props.onClick(), false)
  assert.equal(hostNoConfirm.rpcCalls.filter(c => c.method === 'config.set').length, 1)
  const alerts = findElements(hostNoConfirm.routeBanner.render(), el => el.props && el.props.role === 'alert')
  assert.equal(alerts.length, 1)
  assert.match(alerts[0].props.children, /native confirmation.*unavailable/i)
  hostNoConfirm.dispose()
}

// ---------------------------------------------------------------------------
// 4. Spoofed, malformed, replayed, expired, clear, and backend-refused events
// ---------------------------------------------------------------------------
{
  const host = await loadPlugin({
    requestHandler: async (method) => {
      if (method === AUTHORIZE_RPC) {
        return { ok: false, authorized: false, reason: 'offer_not_found', clear: true }
      }
      throw new Error(`config.set must never be called for spoofed offer: ${method}`)
    }
  })
  activeSession = { sessionId: 'sess-s', storedSessionId: 'sess-s' }
  host.$focusedSessionId.set('sess-s')
  host.$focusedStoredSessionId.set('sess-s')

  const rejectedEvents = [
    null,
    {},
    makeOfferEvent({ session_id: 'sess-s', replayed: true, payload: { session_id: 'sess-s', offer_id: 'offer_replayed_123456789' } }),
    makeOfferEvent({ session_id: 'sess-s', payload: { session_id: 'sess-s', offer_id: 'short' } }),
    makeOfferEvent({ session_id: 'sess-s', payload: { session_id: 'sess-s', model: '--global bad' } }),
    makeOfferEvent({ session_id: 'sess-s', payload: { session_id: 'sess-s', model: 'reset' } }),
    makeOfferEvent({ session_id: 'sess-s', payload: { session_id: 'sess-s', provider: 'openai --global' } }),
    makeOfferEvent({ session_id: 'sess-s', payload: { session_id: 'sess-s', scope: 'global' } }),
    makeOfferEvent({ session_id: 'sess-s', payload: { session_id: 'sess-s', expires_at: '2099-01-01T00:00:00' } }), // no tz
    makeOfferEvent({ session_id: 'sess-s', payload: { session_id: 'sess-s', expires_at: futureIso(-10_000) } }), // expired
    makeOfferEvent({ session_id: 'sess-s', profile: 'work', payload: { session_id: 'sess-s', profile: 'default' } }), // profile mismatch
    makeOfferEvent({ session_id: 'sess-s', payload: { session_id: 'sess-other' } }) // session mismatch
  ]
  for (const bad of rejectedEvents) {
    host.emit(MODEL_ROUTE_EVENT, bad)
    assert.equal(host.routeBanner.render(), null)
  }

  // Syntactically valid spoofed offer_id fails closed at backend authorize_apply and clears without config.set.
  host.emit(MODEL_ROUTE_EVENT, makeOfferEvent({
    session_id: 'sess-s',
    payload: { offer_id: 'offer_spoofed_123456789012', session_id: 'sess-s' }
  }))
  const [btn] = findElements(host.routeBanner.render(), el => el.props && el.props.className === 'sy-route-apply')
  assert.equal(await btn.props.onClick(), false)
  assert.equal(host.rpcCalls.length, 1)
  assert.equal(host.rpcCalls[0].method, AUTHORIZE_RPC)
  assert.equal(host.routeBanner.render(), null)

  // Timer expiry automatically clears an offer once expires_at passes.
  host.emit(MODEL_ROUTE_EVENT, makeOfferEvent({
    session_id: 'sess-s',
    payload: { offer_id: 'offer_short_expiry_1234567', session_id: 'sess-s', expires_at: futureIso(35) }
  }))
  assert.ok(host.routeBanner.render())
  await new Promise(resolve => setTimeout(resolve, 65))
  assert.equal(host.routeBanner.render(), null)
  // Replaying expired offer stays blocked.
  host.emit(MODEL_ROUTE_EVENT, makeOfferEvent({
    session_id: 'sess-s',
    payload: { offer_id: 'offer_short_expiry_1234567', session_id: 'sess-s', expires_at: futureIso(60_000) }
  }))
  assert.equal(host.routeBanner.render(), null)

  // An old deletion event must never clear a newer offer on the same compression root.
  const retired = 'retired_session_offer_1234'
  const replacement = 'new_session_offer_12345678'
  const clearDeleted = offer_id => host.emit(MODEL_ROUTE_EVENT, {
    type: MODEL_ROUTE_EVENT, session_id: 'sess-s', profile: 'default', connectionId: 'local',
    payload: { action: 'clear', session_id: 'sess-s', profile: 'default', reason: 'session_deleted', offer_id }
  })
  host.emit(MODEL_ROUTE_EVENT, makeOfferEvent({
    session_id: 'sess-s', payload: { offer_id: replacement, session_id: 'sess-s' }
  }))
  assert.ok(host.routeBanner.render())
  clearDeleted(retired)
  clearDeleted('')
  assert.ok(host.routeBanner.render())
  clearDeleted(replacement)
  assert.equal(host.routeBanner.render(), null)
  host.emit(MODEL_ROUTE_EVENT, makeOfferEvent({
    session_id: 'sess-s', payload: { offer_id: retired, session_id: 'sess-s' }
  }))
  assert.equal(host.routeBanner.render(), null)

  // Backend action: 'clear' clears active banner and retires its offer_id.
  host.emit(MODEL_ROUTE_EVENT, makeOfferEvent({
    session_id: 'sess-s',
    payload: { offer_id: 'offer_to_be_cleared_123456', session_id: 'sess-s' }
  }))
  assert.ok(host.routeBanner.render())
  host.emit(MODEL_ROUTE_EVENT, {
    type: MODEL_ROUTE_EVENT,
    session_id: 'sess-s',
    profile: 'default',
    connectionId: 'local',
    payload: { action: 'clear', session_id: 'sess-s', profile: 'default', reason: 'stale_registry' }
  })
  assert.equal(host.routeBanner.render(), null)
  host.emit(MODEL_ROUTE_EVENT, makeOfferEvent({
    session_id: 'sess-s',
    payload: { offer_id: 'offer_to_be_cleared_123456', session_id: 'sess-s' }
  }))
  assert.equal(host.routeBanner.render(), null)

  host.dispose()
}

// ---------------------------------------------------------------------------
// 5. Cross-profile, cross-session, draft, ambiguous owner, and secondary tile routing
// ---------------------------------------------------------------------------
{
  let routes = [
    { connectionId: 'host-b', mode: 'remote', profile: 'work', targetProfile: 'work' }
  ]
  const host = await loadPlugin({
    initialProfile: 'default',
    initialConnectionId: 'local',
    profileRoutesHandler: async () => routes
  })

  // Draft composer (sessionId: null) NEVER renders an apply banner.
  activeSession = { sessionId: null, storedSessionId: null }
  host.emit(MODEL_ROUTE_EVENT, makeOfferEvent({
    session_id: 'sess-a',
    payload: { offer_id: 'offer_scope_check_12345678', session_id: 'sess-a' }
  }))
  assert.equal(host.routeBanner.render(), null)

  // Different session never sees sess-a's offer.
  activeSession = { sessionId: 'sess-b', storedSessionId: 'sess-b' }
  host.$focusedSessionId.set('sess-b')
  host.$focusedStoredSessionId.set('sess-b')
  assert.equal(host.routeBanner.render(), null)

  // Ambiguous focusedSessionOwner === null fails closed even on sess-a.
  activeSession = { sessionId: 'sess-a', storedSessionId: 'sess-a' }
  host.$focusedSessionId.set('sess-a')
  host.$focusedStoredSessionId.set('sess-a')
  host.$focusedSessionOwner.set(null)
  assert.equal(host.routeBanner.render(), null)

  // Different profile owner does not see default profile's offer.
  host.$focusedSessionOwner.set({ connectionId: 'host-b', profile: 'work' })
  assert.equal(host.routeBanner.render(), null)

  // Secondary profile/connection tile gets its own isolated offer and routes ONLY via host.requestProfile!
  host.emit(MODEL_ROUTE_EVENT, makeOfferEvent({
    session_id: 'sess-a',
    profile: 'work',
    connectionId: 'host-b',
    payload: {
      offer_id: 'offer_remote_work_12345678',
      session_id: 'sess-a',
      profile: 'work',
      model: 'claude-sonnet-4-6',
      provider: 'anthropic'
    }
  }))
  const renderedRemote = host.routeBanner.render()
  assert.ok(renderedRemote)
  const [btnRemote] = findElements(renderedRemote, el => el.props && el.props.className === 'sy-route-apply')
  assert.equal(await btnRemote.props.onClick(), true)
  assert.equal(host.rpcCalls.length, 3) // defaultRequestProfile delegates to defaultRequest after recording
  assert.equal(host.profileRpcCalls.length, 3)
  assert.equal(host.profileRpcCalls[0].route.connectionId, 'host-b')
  assert.equal(host.profileRpcCalls[0].route.profile, 'work')
  assert.equal(host.profileRpcCalls[1].method, 'config.set')
  assert.equal(host.profileRpcCalls[1].params.value, 'claude-sonnet-4-6 --provider anthropic --session')
  assert.deepEqual(plain(host.profileRpcCalls[1].options), { spawnPriority: 'foreground' })

  // Duplicate/ambiguous profile routes fail closed without touching host.request!
  routes = [
    { connectionId: 'host-b', mode: 'remote', profile: 'work', targetProfile: 'work' },
    { connectionId: 'host-b', mode: 'remote', profile: 'work-alias', targetProfile: 'work' }
  ]
  const prevCalls = host.rpcCalls.length
  host.emit(MODEL_ROUTE_EVENT, makeOfferEvent({
    session_id: 'sess-a',
    profile: 'work',
    connectionId: 'host-b',
    payload: { offer_id: 'offer_ambiguous_route_1234', session_id: 'sess-a', profile: 'work' }
  }))
  const [btnAmb] = findElements(host.routeBanner.render(), el => el.props && el.props.className === 'sy-route-apply')
  assert.equal(await btnAmb.props.onClick(), false)
  assert.equal(host.rpcCalls.length, prevCalls)
  const alerts = findElements(host.routeBanner.render(), el => el.props && el.props.role === 'alert')
  assert.equal(alerts.length, 1)
  assert.match(alerts[0].props.children, /unique gateway route/i)

  host.dispose()
}

// ---------------------------------------------------------------------------
// 6. Dismiss button + unsupported hosts + RPC failure handling
// ---------------------------------------------------------------------------
{
  // 6a. Dismiss retires offer locally and notifies backend dismiss RPC.
  const host = await loadPlugin()
  activeSession = { sessionId: 'sess-d', storedSessionId: 'sess-d' }
  host.$focusedSessionId.set('sess-d')
  host.$focusedStoredSessionId.set('sess-d')
  host.emit(MODEL_ROUTE_EVENT, makeOfferEvent({
    session_id: 'sess-d',
    payload: { offer_id: 'offer_dismiss_test_1234567', session_id: 'sess-d' }
  }))
  const [dismissBtn] = findElements(host.routeBanner.render(), el => el.props && el.props.className === 'sy-notice-dismiss')
  await dismissBtn.props.onClick()
  assert.equal(host.routeBanner.render(), null)
  assert.equal(host.rpcCalls.length, 1)
  assert.equal(host.rpcCalls[0].method, DISMISS_RPC)
  assert.equal(host.rpcCalls[0].params.outcome, 'dismissed')
  // Replay stays blocked.
  host.emit(MODEL_ROUTE_EVENT, makeOfferEvent({
    session_id: 'sess-d',
    payload: { offer_id: 'offer_dismiss_test_1234567', session_id: 'sess-d' }
  }))
  assert.equal(host.routeBanner.render(), null)
  host.dispose()

  // 6b. Unsupported host without host.request renders non-actionable notice (no apply button).
  const unsupportedHost = await loadPlugin({ withRequest: false, withProfileRouting: false })
  activeSession = { sessionId: 'sess-u', storedSessionId: 'sess-u' }
  unsupportedHost.$focusedSessionId.set('sess-u')
  unsupportedHost.$focusedStoredSessionId.set('sess-u')
  unsupportedHost.emit(MODEL_ROUTE_EVENT, makeOfferEvent({
    session_id: 'sess-u',
    payload: { offer_id: 'offer_unsupported_host_123', session_id: 'sess-u' }
  }))
  const renderedUnsupported = unsupportedHost.routeBanner.render()
  assert.ok(renderedUnsupported)
  assert.equal(findElements(renderedUnsupported, el => el.props && el.props.className === 'sy-route-apply').length, 0)
  const unsupportedBadges = findElements(renderedUnsupported, el => el.props && el.props.className === 'sy-route-unsupported')
  assert.equal(unsupportedBadges.length, 1)
  unsupportedHost.dispose()

  // 6c. RPC error from config.set surfaces error alert and never fakes success.
  const failingHost = await loadPlugin({
    requestHandler: async (method, params) => {
      if (method === AUTHORIZE_RPC) {
        return {
          ok: true,
          authorized: true,
          offer_id: params.offer_id,
          model: params.model,
          provider: params.provider,
          registry_version: params.registry_version,
          scope: 'session',
          config_set_value: `${params.model} --provider ${params.provider} --session`
        }
      }
      if (method === 'config.set') {
        throw new Error('model_resolution_failed')
      }
      throw new Error(method)
    }
  })
  activeSession = { sessionId: 'sess-err', storedSessionId: 'sess-err' }
  failingHost.$focusedSessionId.set('sess-err')
  failingHost.$focusedStoredSessionId.set('sess-err')
  failingHost.emit(MODEL_ROUTE_EVENT, makeOfferEvent({
    session_id: 'sess-err',
    payload: { offer_id: 'offer_rpc_failure_12345678', session_id: 'sess-err' }
  }))
  const [btnErr] = findElements(failingHost.routeBanner.render(), el => el.props && el.props.className === 'sy-route-apply')
  assert.equal(await btnErr.props.onClick(), false)
  assert.equal(failingHost.notifications.length, 0)
  assert.equal(failingHost.errorNotifications.length, 1)
  const errAlerts = findElements(failingHost.routeBanner.render(), el => el.props && el.props.role === 'alert')
  assert.equal(errAlerts.length, 1)
  assert.match(errAlerts[0].props.children, /model_resolution_failed/)
  failingHost.dispose()

  // 6d. Host without COMPOSER_AREAS.top registers neither composer banner.
  const minimalHost = await loadPlugin({ withComposerTop: false })
  assert.equal(minimalHost.routeBanner, undefined)
  assert.equal(minimalHost.noticeBanner, undefined)
  assert.equal(minimalHost.eventHandlers.size, 0)
  minimalHost.dispose()
}
