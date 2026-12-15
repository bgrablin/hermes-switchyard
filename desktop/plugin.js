/* Hermes Switchyard — Desktop & Web UI activity notice renderer.
 *
 * Renders verified turn activity out-of-band above the composer via
 * `COMPOSER_AREAS.top` and `plugin.hermes-switchyard.notice` session events
 * (`ctx.emit_to_session`), and continues claiming the `switchyard-notice`
 * transcript directive for any historical card rows. Uses a teal -> cyan ->
 * warm amber-copper gradient and a rail-switch glyph so verified Switchyard
 * rows stand apart from both assistant prose and Hermes's Self-improvement
 * review rows (brain icon, gold -> rose -> lavender).
 */
import * as sdk from '@hermes/plugin-sdk'
import { jsx, jsxs } from 'react/jsx-runtime'

const STYLE_ID = 'hermes-switchyard-notice-style'
const DIRECTIVE_NAME = 'switchyard-notice'
const NOTICE_EVENT = 'plugin.hermes-switchyard.notice'
const MESSAGE_START_EVENT = 'message.start'
const MESSAGE_COMPLETE_EVENT = 'message.complete'
const SESSION_INFO_EVENT = 'session.info'
const COMPOSER_NOTICE_ID = 'switchyard-composer-notice'
const MAX_SESSIONS = 128
const MAX_ALIASES = MAX_SESSIONS * 2
const MAX_RUNTIMES_PER_STORED = 4
const MAX_RETIRED_TURNS_PER_SESSION = 32
const MAX_SESSION_ID_LEN = 256
const MAX_TURN_ID_LEN = 512
const CTRL_RE = /[\u0000-\u001f\u007f]+/g

const NOTICE_CSS = `
@keyframes sy-notice-reveal {
  from {
    opacity: 0;
    transform: translateY(2px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}

@keyframes sy-notice-sheen {
  0% {
    background-position: 100% 50%;
  }
  100% {
    background-position: 0% 50%;
  }
}

.sy-notice-row {
  --sy-accent: #69dfd2;
  --sy-ink: var(--ui-text-primary, #e6edf4);
  --sy-note: var(--ui-text-secondary, #b6c5d2);
  --sy-amber: #ffb874;
  container: sy-notice / inline-size;
  width: 100%;
  min-width: 0;
  margin-block: 0.25rem;
  font-size: max(13px, 0.8125rem);
  font-variant-numeric: tabular-nums;
  line-height: 1.45;
  color: var(--sy-ink);
  animation: sy-notice-reveal 240ms ease-out both;
}

:root:not(.dark) .sy-notice-row {
  --sy-accent: #08665f;
  --sy-ink: var(--ui-text-primary, #162b37);
  --sy-note: var(--ui-text-secondary, #475569);
  --sy-amber: #96430b;
}

.sy-notice-content {
  position: relative;
  display: grid;
  grid-template-columns: auto minmax(0, 1fr) auto;
  grid-template-areas: "brand primary hint" ". detail detail";
  align-items: center;
  gap: 0 0.875rem;
  padding: 0.625rem 0.75rem 0.625rem 1rem;
  border-radius: 0.45rem;
  background: linear-gradient(105deg, color-mix(in srgb, var(--sy-accent) 9%, transparent), transparent 90%);
}

.sy-notice-content.sy-notice-dismissible {
  grid-template-columns: auto minmax(0, 1fr) auto auto;
  grid-template-areas: "brand primary hint dismiss" ". detail detail .";
}

.sy-notice-content::before {
  position: absolute;
  content: '';
  inset: 0.35rem auto 0.35rem 0;
  width: 3px;
  border-radius: 3px;
  background: linear-gradient(#20bea8, #2ebbdc 62%, #ef9a46);
}

.sy-notice-brand {
  grid-area: brand;
  display: inline-flex;
  align-items: center;
  gap: 0.375rem;
  color: var(--sy-accent);
  font-weight: 700;
  letter-spacing: -0.015em;
}

.sy-notice-title {
  background: linear-gradient(105deg, var(--sy-accent) 12%, var(--sy-ink) 48%,
    var(--sy-amber) 72%, var(--sy-accent) 92%) 0% 50% / 200% 100%;
  -webkit-background-clip: text;
  background-clip: text;
  -webkit-text-fill-color: transparent;
  animation: sy-notice-sheen 850ms ease-out 1;
}

.sy-notice-primary {
  grid-area: primary;
  overflow-wrap: anywhere;
  font-weight: 550;
}

.sy-notice-detail {
  grid-area: detail;
  display: flex;
  flex-wrap: wrap;
  gap: 0.125rem 1rem;
  margin-top: 0.22rem;
  color: var(--sy-note);
}

.sy-notice-detail > span {
  overflow-wrap: anywhere;
  min-width: 0;
}

.sy-notice-hint {
  grid-area: hint;
  color: var(--sy-note);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: inherit;
  overflow-wrap: anywhere;
}

.sy-notice-dismiss {
  grid-area: dismiss;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 1.375rem;
  height: 1.375rem;
  padding: 0;
  border: 0;
  border-radius: 0.25rem;
  background: transparent;
  color: var(--sy-note);
  font: inherit;
  font-size: 1rem;
  line-height: 1;
  cursor: pointer;
  opacity: 0.75;
  transition: opacity 150ms ease, color 150ms ease, background-color 150ms ease;
}

.sy-notice-dismiss:hover,
.sy-notice-dismiss:focus-visible {
  opacity: 1;
  color: var(--sy-ink);
  background: color-mix(in srgb, var(--sy-accent) 14%, transparent);
  outline: none;
}

@container sy-notice (max-width: 32rem) {
  .sy-notice-content {
    grid-template-columns: minmax(0, 1fr) auto;
    grid-template-areas: "brand hint" "primary primary" "detail detail";
  }
  .sy-notice-content.sy-notice-dismissible {
    grid-template-columns: minmax(0, 1fr) auto auto;
    grid-template-areas: "brand hint dismiss" "primary primary primary" "detail detail detail";
  }
  .sy-notice-primary { margin-top: 0.25rem; }
}

@container sy-notice (max-width: 17rem) {
  .sy-notice-content {
    grid-template-columns: minmax(0, 1fr);
    grid-template-areas: "brand" "primary" "detail" "hint";
  }
  .sy-notice-content.sy-notice-dismissible {
    grid-template-columns: minmax(0, 1fr) auto;
    grid-template-areas: "brand dismiss" "primary primary" "detail detail" "hint hint";
  }
  .sy-notice-hint { margin-top: 0.25rem; }
}

@media (forced-colors: active) {
  .sy-notice-content { border-inline-start: 3px solid CanvasText; }
  .sy-notice-title { background: none; -webkit-text-fill-color: currentColor; }
}

@media (prefers-reduced-motion: reduce) {
  .sy-notice-row,
  .sy-notice-title,
  .sy-notice-dismiss {
    animation: none;
    transition: none;
  }
}
`

function sanitizeField(value, maxLen) {
  if (typeof value !== 'string') return ''
  const cleaned = value.replace(CTRL_RE, ' ').trim()
  return cleaned.length > maxLen ? `${cleaned.slice(0, maxLen - 1)}\u2026` : cleaned
}

function ensureStyleTag() {
  if (typeof document === 'undefined' || !document.head) return () => {}
  let el = document.getElementById(STYLE_ID)
  if (!el) {
    el = document.createElement('style')
    el.id = STYLE_ID
    el.textContent = NOTICE_CSS
    document.head.appendChild(el)
  }
  return () => {
    const existing = document.getElementById(STYLE_ID)
    if (existing && existing.parentNode) {
      existing.parentNode.removeChild(existing)
    }
  }
}

function RailSwitchGlyph() {
  return jsxs('svg', {
    width: 14,
    height: 14,
    viewBox: '0 0 16 16',
    fill: 'none',
    'aria-hidden': 'true',
    children: [
      jsx('path', {
        d: 'M2 11.5H14',
        stroke: 'currentColor',
        strokeWidth: 1.5,
        strokeLinecap: 'round'
      }),
      jsx('path', {
        d: 'M5.5 11.5C7.6 11.5 8.4 5 11.2 4.5H14',
        stroke: 'currentColor',
        strokeWidth: 1.5,
        strokeLinecap: 'round',
        strokeLinejoin: 'round'
      }),
      jsx('circle', {
        cx: 13.2,
        cy: 4.5,
        r: 1.4,
        fill: 'var(--sy-amber)'
      }),
      jsx('circle', {
        cx: 3,
        cy: 11.5,
        r: 1.15,
        fill: 'currentColor'
      })
    ]
  })
}

export function SwitchyardNoticeRow({ attrs, source, onDismiss }) {
  // Only render styled rows from verified system directives (Hermes passes
  // source === '' for ClaimedDirective) or verified session notice events.
  // Prose `::switchyard-notice{...}` from model output keeps its literal
  // source text so it cannot spoof a card.
  if (typeof source === 'string' && source.length > 0) {
    return source
  }
  if (source !== '') return null
  const safe = attrs && typeof attrs === 'object' ? attrs : {}
  const primary = sanitizeField(safe.primary, 280)
  const detail = sanitizeField(safe.detail, 320)
  const hint = sanitizeField(safe.hint, 48)
  if (!primary && !detail) {
    return null
  }
  const facts = detail.split(' · ').filter(Boolean)
  const dismissible = typeof onDismiss === 'function'
  return jsx('div', {
    className: 'sy-notice-row',
    role: 'status',
    'aria-label': `Switchyard: ${[primary, detail].filter(Boolean).join(' \u00b7 ')}`,
    children: jsxs('div', {
      className: dismissible ? 'sy-notice-content sy-notice-dismissible' : 'sy-notice-content',
      children: [
        jsxs('span', {
          className: 'sy-notice-brand',
          children: [
            jsx(RailSwitchGlyph, {}),
            jsx('span', { className: 'sy-notice-title', children: 'Switchyard' })
          ]
        }),
        jsx('span', { className: 'sy-notice-primary', children: primary || detail }),
        primary && facts.length > 0 && jsx('span', {
          className: 'sy-notice-detail',
          children: facts.map((fact, i) => jsx('span', { children: fact }, i))
        }),
        hint && jsx('code', { className: 'sy-notice-hint', children: hint }),
        dismissible && jsx('button', {
          type: 'button',
          className: 'sy-notice-dismiss',
          'aria-label': 'Dismiss Switchyard notice',
          onClick: onDismiss,
          children: '\u00d7'
        })
      ]
    })
  })
}

const plugin = {
  id: 'hermes-switchyard',
  name: 'Hermes Switchyard',
  description: 'Out-of-band Desktop and Web activity banners for verified Hermes Switchyard turns.',
  register(ctx) {
    const removeStyle = ensureStyleTag()
    const disposers = []
    let resetState = null

    const area = sdk.TRANSCRIPT_DIRECTIVE_AREA || 'transcript.directives'
    ctx.register({
      id: DIRECTIVE_NAME,
      area,
      data: {
        name: DIRECTIVE_NAME,
        render: (props) => jsx(SwitchyardNoticeRow, props)
      }
    })

    const composerTop = sdk.COMPOSER_AREAS && sdk.COMPOSER_AREAS.top
    if (
      composerTop &&
      typeof sdk.atom === 'function' &&
      typeof sdk.useValue === 'function' &&
      typeof sdk.useComposerSession === 'function'
    ) {
      const $notices = sdk.atom({})
      const runtimeToStored = new Map()
      const storedToRuntimes = new Map()
      const retiredTurns = new Map()
      const seenStarts = new Map()
      const busySessions = new Set()

      function touchMap(map, key, value, maxSize, onEvict) {
        map.delete(key)
        map.set(key, value)
        while (map.size > maxSize) {
          const oldestKey = map.keys().next().value
          const oldestValue = map.get(oldestKey)
          map.delete(oldestKey)
          if (typeof onEvict === 'function') {
            onEvict(oldestKey, oldestValue)
          }
        }
      }

      function removeAliasLink(runtimeId, storedId) {
        if (runtimeToStored.get(runtimeId) === storedId) {
          runtimeToStored.delete(runtimeId)
        }
        const runtimes = storedToRuntimes.get(storedId)
        if (runtimes) {
          runtimes.delete(runtimeId)
          if (runtimes.size === 0) {
            storedToRuntimes.delete(storedId)
          }
        }
      }

      function linkSessionAlias(runtimeId, storedId) {
        const rt = sanitizeField(runtimeId, MAX_SESSION_ID_LEN)
        const st = sanitizeField(storedId, MAX_SESSION_ID_LEN)
        if (!rt || !st || rt === st) return
        if (runtimeToStored.get(st) === rt) {
          removeAliasLink(st, rt)
        }
        const previousStored = runtimeToStored.get(rt)
        if (previousStored && previousStored !== st) {
          removeAliasLink(rt, previousStored)
        }
        touchMap(runtimeToStored, rt, st, MAX_ALIASES, (evictedRt, evictedSt) => {
          const set = storedToRuntimes.get(evictedSt)
          if (set) {
            set.delete(evictedRt)
            if (set.size === 0) storedToRuntimes.delete(evictedSt)
          }
        })
        const runtimes = storedToRuntimes.get(st) || new Set()
        runtimes.delete(rt)
        runtimes.add(rt)
        while (runtimes.size > MAX_RUNTIMES_PER_STORED) {
          const oldestRt = runtimes.values().next().value
          runtimes.delete(oldestRt)
          if (runtimeToStored.get(oldestRt) === st) {
            runtimeToStored.delete(oldestRt)
          }
        }
        touchMap(storedToRuntimes, st, runtimes, MAX_SESSIONS, (evictedSt, evictedSet) => {
          for (const member of evictedSet) {
            if (runtimeToStored.get(member) === evictedSt) {
              runtimeToStored.delete(member)
            }
          }
        })
      }

      function canonicalSessionKey(sid) {
        return runtimeToStored.get(sid) || sid
      }

      function sessionAliases(sid) {
        if (!sid) return []
        const canonical = canonicalSessionKey(sid)
        const aliases = [canonical]
        if (sid !== canonical) {
          aliases.push(sid)
        }
        const runtimes = storedToRuntimes.get(canonical)
        if (runtimes) {
          for (const rt of runtimes) {
            if (!aliases.includes(rt)) aliases.push(rt)
          }
        }
        return aliases
      }

      function executionKeyForEvent(event) {
        if (!event || typeof event !== 'object') return ''
        const admissionId = sanitizeField(event.admission_id, 256)
        if (admissionId) return `adm:${admissionId}`
        const epoch = typeof event.authority_epoch === 'number' && Number.isFinite(event.authority_epoch)
          ? String(event.authority_epoch)
          : ''
        const generation = typeof event.execution_generation === 'number' && Number.isFinite(event.execution_generation)
          ? String(event.execution_generation)
          : ''
        return generation ? `gen:${epoch}:${generation}` : ''
      }

      function frameKeyForEvent(event) {
        if (!event || typeof event !== 'object') return ''
        if (typeof event.seq !== 'number' || !Number.isFinite(event.seq)) return ''
        const epoch = sanitizeField(event.replay_epoch || event.replayEpoch, 128)
        return `seq:${epoch}:${event.seq}`
      }

      function markBoundedToken(map, sid, token) {
        if (!sid || !token) return
        const canonical = canonicalSessionKey(sid)
        const set = map.get(canonical) || new Set()
        set.delete(token)
        set.add(token)
        while (set.size > MAX_RETIRED_TURNS_PER_SESSION) {
          set.delete(set.values().next().value)
        }
        touchMap(map, canonical, set, MAX_SESSIONS)
      }

      function hasBoundedToken(map, sid, token) {
        if (!sid || !token) return false
        for (const alias of sessionAliases(sid)) {
          const set = map.get(alias)
          if (set && set.has(token)) {
            return true
          }
        }
        return false
      }

      function markTurnRetired(sid, retireKey) {
        markBoundedToken(retiredTurns, sid, retireKey)
      }

      function isTurnRetired(sid, retireKey) {
        return hasBoundedToken(retiredTurns, sid, retireKey)
      }

      function retireSessionNotice(sid, extraAliases) {
        const cleanSid = sanitizeField(sid, MAX_SESSION_ID_LEN)
        if (!cleanSid) return
        if (Array.isArray(extraAliases) && extraAliases.length >= 2) {
          linkSessionAlias(extraAliases[0], extraAliases[1])
        }
        const aliases = sessionAliases(cleanSid)
        if (Array.isArray(extraAliases)) {
          for (const extra of extraAliases) {
            const cleanExtra = sanitizeField(extra, MAX_SESSION_ID_LEN)
            if (cleanExtra && !aliases.includes(cleanExtra)) {
              aliases.push(cleanExtra)
            }
          }
        }
        const current = $notices.get()
        if (!current) return
        let next = null
        for (const key of aliases) {
          if (!Object.hasOwn(current, key)) continue
          const existing = current[key]
          if (existing && existing.retireKey) {
            markTurnRetired(cleanSid, existing.retireKey)
          }
          if (!next) next = { ...current }
          delete next[key]
        }
        if (next) {
          $notices.set(next)
        }
      }

      function isSessionBusy(sid) {
        for (const alias of sessionAliases(sid)) {
          if (busySessions.has(alias)) return true
        }
        return false
      }

      function markActiveNoticeObservedBusy(sid) {
        const cleanSid = sanitizeField(sid, MAX_SESSION_ID_LEN)
        if (!cleanSid) return
        const current = $notices.get()
        if (!current) return
        for (const alias of sessionAliases(cleanSid)) {
          const existing = Object.hasOwn(current, alias) ? current[alias] : null
          if (existing && !existing.observedBusy) {
            existing.observedBusy = true
          }
        }
      }

      function recordNotice(event) {
        if (!event || typeof event !== 'object') return
        if (event.replayed === true) return
        const payload = event.payload && typeof event.payload === 'object' ? event.payload : null
        if (!payload) return
        const eventSid = sanitizeField(event.session_id, MAX_SESSION_ID_LEN)
        const payloadSid = sanitizeField(payload.session_id, MAX_SESSION_ID_LEN)
        const sid = eventSid || payloadSid
        if (!sid) return
        const primary = sanitizeField(payload.primary, 280)
        const detail = sanitizeField(payload.detail, 320)
        const hint = sanitizeField(payload.hint, 48)
        const turnId = sanitizeField(payload.turn_id, MAX_TURN_ID_LEN)
        if (!primary && !detail) return
        const retireKey = turnId || frameKeyForEvent(event)
        if (retireKey && isTurnRetired(sid, retireKey)) return
        syncFocusedAlias()
        const executionKey = executionKeyForEvent(event)
        if (executionKey) {
          markBoundedToken(seenStarts, sid, executionKey)
        }
        const canonical = canonicalSessionKey(sid)
        const aliases = sessionAliases(sid)
        const current = $notices.get() || {}
        let existing = Object.hasOwn(current, canonical) ? current[canonical] : null
        if (!existing) {
          for (const alias of aliases) {
            if (Object.hasOwn(current, alias)) {
              existing = current[alias]
              break
            }
          }
        }
        const observedBusy = Boolean(
          isSessionBusy(sid) ||
          (existing && turnId && existing.turnId === turnId && existing.observedBusy)
        )
        const hasAliasDuplicate = aliases.some(alias => alias !== canonical && Object.hasOwn(current, alias))
        if (
          existing &&
          Object.hasOwn(current, canonical) &&
          !hasAliasDuplicate &&
          existing.primary === primary &&
          existing.detail === detail &&
          existing.hint === hint &&
          existing.turnId === turnId &&
          existing.retireKey === retireKey &&
          existing.executionKey === executionKey
        ) {
          if (observedBusy && !existing.observedBusy) {
            existing.observedBusy = true
          }
          return
        }
        const next = { ...current }
        for (const alias of aliases) {
          delete next[alias]
        }
        next[canonical] = { primary, detail, hint, turnId, retireKey, executionKey, observedBusy }
        const keys = Object.keys(next)
        while (keys.length > MAX_SESSIONS) {
          delete next[keys.shift()]
        }
        $notices.set(next)
      }

      function handleMessageStart(event) {
        if (!event || typeof event !== 'object') return
        const sid = sanitizeField(event.session_id, MAX_SESSION_ID_LEN)
        if (!sid) return
        syncFocusedAlias()
        const payload = event.payload && typeof event.payload === 'object' ? event.payload : null
        const streamTurnId = sanitizeField(payload && payload.turn_id, MAX_TURN_ID_LEN)
        const streamToken = streamTurnId ? `turn:${streamTurnId}` : ''
        const execKey = executionKeyForEvent(event)
        const recordStartTokens = () => {
          if (streamToken) markBoundedToken(seenStarts, sid, streamToken)
          if (execKey) markBoundedToken(seenStarts, sid, execKey)
        }
        if (event.replayed === true) {
          recordStartTokens()
          return
        }
        if (
          (streamToken && hasBoundedToken(seenStarts, sid, streamToken)) ||
          (execKey && hasBoundedToken(seenStarts, sid, execKey))
        ) {
          recordStartTokens()
          return
        }
        if (execKey) {
          const current = $notices.get() || {}
          for (const alias of sessionAliases(sid)) {
            const active = Object.hasOwn(current, alias) ? current[alias] : null
            if (active && active.executionKey && active.executionKey === execKey) {
              recordStartTokens()
              return
            }
          }
        }
        recordStartTokens()
        retireSessionNotice(sid)
      }

      function handleMessageComplete(event) {
        if (!event || typeof event !== 'object') return
        const sid = sanitizeField(event.session_id, MAX_SESSION_ID_LEN)
        if (!sid) return
        markActiveNoticeObservedBusy(sid)
      }

      function handleSessionInfo(event) {
        if (!event || typeof event !== 'object') return
        const runtimeSid = sanitizeField(event.session_id, MAX_SESSION_ID_LEN)
        const payload = event.payload && typeof event.payload === 'object' ? event.payload : null
        if (!payload) return
        const storedSid = sanitizeField(payload.stored_session_id, MAX_SESSION_ID_LEN)
        if (runtimeSid && storedSid && runtimeSid !== storedSid) {
          linkSessionAlias(runtimeSid, storedSid)
        }
        if (payload.running === false && runtimeSid) {
          markActiveNoticeObservedBusy(runtimeSid)
        }
      }

      function syncFocusedAlias() {
        const hostState = sdk.host && sdk.host.state
        if (!hostState) return
        const focusedRuntime = hostState.focusedSessionId && typeof hostState.focusedSessionId.get === 'function'
          ? sanitizeField(hostState.focusedSessionId.get(), MAX_SESSION_ID_LEN)
          : ''
        const focusedStored = hostState.focusedStoredSessionId && typeof hostState.focusedStoredSessionId.get === 'function'
          ? sanitizeField(hostState.focusedStoredSessionId.get(), MAX_SESSION_ID_LEN)
          : ''
        if (focusedRuntime && focusedStored && focusedRuntime !== focusedStored) {
          linkSessionAlias(focusedRuntime, focusedStored)
        }
      }

      function handleBusyBySession(nextMap) {
        const nextBusy = new Set()
        if (nextMap && typeof nextMap === 'object') {
          for (const [rawSid, isBusy] of Object.entries(nextMap)) {
            if (!isBusy) continue
            const sid = sanitizeField(rawSid, MAX_SESSION_ID_LEN)
            if (sid) nextBusy.add(sid)
          }
        }
        syncFocusedAlias()
        for (const sid of nextBusy) {
          if (busySessions.has(sid)) continue
          const current = $notices.get() || {}
          let absorbedLiveCatchUp = false
          for (const alias of sessionAliases(sid)) {
            const active = Object.hasOwn(current, alias) ? current[alias] : null
            if (active && !active.observedBusy) {
              active.observedBusy = true
              absorbedLiveCatchUp = true
            }
          }
          if (!absorbedLiveCatchUp) {
            retireSessionNotice(sid)
          }
        }
        busySessions.clear()
        for (const sid of nextBusy) {
          busySessions.add(sid)
        }
      }

      function subscribeEvent(type, handler) {
        let off = null
        if (typeof ctx.onEvent === 'function') {
          off = ctx.onEvent(type, handler)
        } else if (sdk.host && typeof sdk.host.onEvent === 'function') {
          off = sdk.host.onEvent(type, handler)
        }
        if (typeof off === 'function') {
          disposers.push(off)
        }
      }

      subscribeEvent(NOTICE_EVENT, recordNotice)
      subscribeEvent(MESSAGE_START_EVENT, handleMessageStart)
      subscribeEvent(MESSAGE_COMPLETE_EVENT, handleMessageComplete)
      subscribeEvent(SESSION_INFO_EVENT, handleSessionInfo)

      const busyAtom = sdk.host && sdk.host.state && sdk.host.state.busyBySession
      if (busyAtom && typeof busyAtom.listen === 'function') {
        if (typeof busyAtom.get === 'function') {
          const initial = busyAtom.get()
          if (initial && typeof initial === 'object') {
            for (const [rawSid, isBusy] of Object.entries(initial)) {
              if (!isBusy) continue
              const sid = sanitizeField(rawSid, MAX_SESSION_ID_LEN)
              if (sid) busySessions.add(sid)
            }
          }
        }
        const offBusy = busyAtom.listen(handleBusyBySession)
        if (typeof offBusy === 'function') {
          disposers.push(offBusy)
        }
      }

      resetState = () => {
        $notices.set({})
        runtimeToStored.clear()
        storedToRuntimes.clear()
        retiredTurns.clear()
        seenStarts.clear()
        busySessions.clear()
      }

      function SwitchyardComposerNotice() {
        const session = sdk.useComposerSession() || {}
        const notices = sdk.useValue($notices) || {}
        const storedId = sanitizeField(session.storedSessionId, MAX_SESSION_ID_LEN)
        const runtimeId = sanitizeField(session.sessionId, MAX_SESSION_ID_LEN)
        const candidates = []
        for (const key of [storedId, runtimeId, ...sessionAliases(storedId), ...sessionAliases(runtimeId)]) {
          if (key && !candidates.includes(key)) candidates.push(key)
        }
        const matchKey = candidates.find(key => Object.hasOwn(notices, key)) || ''
        if (!matchKey) return null
        return jsx(SwitchyardNoticeRow, {
          attrs: notices[matchKey],
          source: '',
          onDismiss: () => retireSessionNotice(matchKey, [runtimeId, storedId])
        })
      }

      ctx.register({
        id: COMPOSER_NOTICE_ID,
        area: composerTop,
        render: () => jsx(SwitchyardComposerNotice, {})
      })
    }

    if (typeof ctx.onDispose === 'function') {
      ctx.onDispose(() => {
        removeStyle()
        while (disposers.length > 0) {
          const off = disposers.pop()
          if (typeof off === 'function') {
            off()
          }
        }
        if (typeof resetState === 'function') {
          resetState()
          resetState = null
        }
      })
    }
  }
}

export default plugin
