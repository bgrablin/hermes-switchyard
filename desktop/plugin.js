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
const MODEL_ROUTE_EVENT = 'plugin.hermes-switchyard.model_route_recommendation'
const MODEL_ROUTE_AUTHORIZE_RPC = 'plugin.hermes-switchyard.model_route.authorize_apply'
const MODEL_ROUTE_DISMISS_RPC = 'plugin.hermes-switchyard.model_route.dismiss'
const MESSAGE_START_EVENT = 'message.start'
const MESSAGE_COMPLETE_EVENT = 'message.complete'
const SESSION_INFO_EVENT = 'session.info'
const COMPOSER_NOTICE_ID = 'switchyard-composer-notice'
const MODEL_ROUTE_CONTRIB_ID = 'switchyard-model-route-recommendation'
const MAX_SESSIONS = 128
const MAX_MODEL_OFFERS = 64
const MAX_RETIRED_OFFERS = 256
const MAX_ALIASES = MAX_SESSIONS * 2
const MAX_RUNTIMES_PER_STORED = 4
const MAX_RETIRED_TURNS_PER_SESSION = 32
const MAX_SESSION_ID_LEN = 256
const MAX_TURN_ID_LEN = 512
const MAX_TIMER_DELAY_MS = 2147483647
const CTRL_RE = /[\u0000-\u001f\u007f]+/g
const OFFER_ID_RE = /^[A-Za-z0-9_-]{16,128}$/
const SAFE_SWITCH_TOKEN_RE = /^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}$/
const TZ_ISO_RE = /(?:Z|[+-]\d{2}:\d{2})$/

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
  .sy-route-apply { border: 1px solid ButtonText; }
}

@media (prefers-reduced-motion: reduce) {
  .sy-notice-row,
  .sy-notice-title,
  .sy-notice-dismiss,
  .sy-route-apply {
    animation: none;
    transition: none;
  }
}

.sy-route-content {
  grid-template-columns: auto minmax(0, 1fr) auto auto;
  grid-template-areas: "brand primary actions dismiss" ". detail detail ." ". status status .";
}

.sy-route-actions {
  grid-area: actions;
  display: inline-flex;
  align-items: center;
  gap: 0.5rem;
}

.sy-route-apply {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 0.25rem 0.625rem;
  border: 1px solid color-mix(in srgb, var(--sy-accent) 45%, transparent);
  border-radius: 0.35rem;
  background: color-mix(in srgb, var(--sy-accent) 16%, transparent);
  color: var(--sy-ink);
  font: inherit;
  font-weight: 600;
  font-size: 0.78rem;
  line-height: 1.3;
  cursor: pointer;
  white-space: nowrap;
  transition: background-color 150ms ease, border-color 150ms ease, opacity 150ms ease;
}

.sy-route-apply:hover:not(:disabled),
.sy-route-apply:focus-visible:not(:disabled) {
  background: color-mix(in srgb, var(--sy-accent) 26%, transparent);
  border-color: var(--sy-accent);
  outline: none;
}

.sy-route-apply:disabled {
  opacity: 0.55;
  cursor: default;
}

.sy-route-status {
  grid-area: status;
  margin-top: 0.25rem;
  font-size: 0.78rem;
  color: var(--sy-amber);
  overflow-wrap: anywhere;
}

.sy-route-unsupported {
  grid-area: actions;
  color: var(--sy-note);
  font-size: 0.78rem;
  white-space: nowrap;
}

@container sy-notice (max-width: 32rem) {
  .sy-route-content {
    grid-template-columns: minmax(0, 1fr) auto;
    grid-template-areas: "brand dismiss" "primary primary" "detail detail" "actions actions" "status status";
  }
  .sy-route-actions,
  .sy-route-unsupported { margin-top: 0.35rem; }
}
`

function sanitizeField(value, maxLen) {
  if (typeof value !== 'string') return ''
  const cleaned = value.replace(CTRL_RE, ' ').trim()
  return cleaned.length > maxLen ? `${cleaned.slice(0, maxLen - 1)}\u2026` : cleaned
}

function normalizeProfile(value) {
  if (typeof value !== 'string') return ''
  return value.replace(CTRL_RE, '').trim().toLowerCase()
}

function validateSwitchToken(value, forbidReset) {
  if (typeof value !== 'string') return ''
  const cleaned = value.trim()
  if (!cleaned || !SAFE_SWITCH_TOKEN_RE.test(cleaned)) return ''
  if (forbidReset && cleaned.toLowerCase() === 'reset') return ''
  return cleaned
}

function parseExpiryMs(value) {
  if (typeof value !== 'string') return NaN
  const cleaned = value.trim()
  if (!cleaned || !TZ_ISO_RE.test(cleaned)) return NaN
  const parsed = Date.parse(cleaned)
  return Number.isFinite(parsed) ? parsed : NaN
}

const AUTH_REFUSAL_MESSAGES = {
  offer_expired: 'Approved model recommendation expired; model unchanged.',
  offer_retired: 'Approved model recommendation is no longer active; model unchanged.',
  offer_not_found: 'Approved model recommendation could not be verified; model unchanged.',
  session_mismatch: 'Recommendation belongs to a different session; model unchanged.',
  offer_payload_mismatch: 'Recommendation details did not match the server offer; model unchanged.',
  feature_disabled: 'Desktop approved-model apply is disabled in plugin settings.',
  registry_version_changed: 'Approved model registry changed; request a new recommendation.',
  registry_expired: 'Approved model registry expired; model unchanged.',
  registry_invalid: 'Approved model registry is invalid; model unchanged.',
  approval_revoked: 'Recommended model is no longer approved in the active profile registry; model unchanged.',
  unsafe_model_token: 'Recommended model identifier is not eligible for session switching.',
  offer_manager_closed: 'Switchyard plugin reloaded; request a new recommendation.'
}

function refusalMessageFor(reason) {
  if (typeof reason === 'string' && Object.hasOwn(AUTH_REFUSAL_MESSAGES, reason)) {
    return AUTH_REFUSAL_MESSAGES[reason]
  }
  return 'Approved model switch was refused; model unchanged.'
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

export function SwitchyardModelRouteRow({ offer, applyState, canApply, onApply, onDismiss }) {
  if (!offer || typeof offer !== 'object') return null
  const model = validateSwitchToken(offer.model, true)
  const provider = validateSwitchToken(offer.provider, false)
  const registryVersion = sanitizeField(offer.registryVersion, 128)
  if (!model || !provider || !registryVersion) return null
  const note = sanitizeField(offer.note, 200)
  const primary = `Recommended model: ${model} (${provider})`
  const facts = [`Registry ${registryVersion}`, 'Session-only (next turns)']
  if (note) facts.push(note)
  const applying = Boolean(applyState && applyState.status === 'applying')
  const errorMessage = applyState && applyState.status === 'error'
    ? sanitizeField(applyState.message, 240)
    : ''
  const actionable = Boolean(canApply && typeof onApply === 'function')
  return jsx('div', {
    className: 'sy-notice-row sy-route-row',
    role: 'region',
    'aria-label': `Switchyard approved model recommendation: ${model} (${provider})`,
    children: jsxs('div', {
      className: 'sy-notice-content sy-route-content',
      children: [
        jsxs('span', {
          className: 'sy-notice-brand',
          children: [
            jsx(RailSwitchGlyph, {}),
            jsx('span', { className: 'sy-notice-title', children: 'Switchyard' })
          ]
        }),
        jsx('span', { className: 'sy-notice-primary', children: primary }),
        jsx('span', {
          className: 'sy-notice-detail',
          children: facts.map((fact, i) => jsx('span', { children: fact }, i))
        }),
        actionable
          ? jsx('span', {
            className: 'sy-route-actions',
            children: jsx('button', {
              type: 'button',
              className: 'sy-route-apply',
              disabled: applying,
              onClick: onApply,
              children: applying ? 'Applying\u2026' : 'Switch for this session'
            })
          })
          : jsx('span', {
            className: 'sy-route-unsupported',
            children: 'Session switch unavailable on this Desktop build'
          }),
        typeof onDismiss === 'function' && jsx('button', {
          type: 'button',
          className: 'sy-notice-dismiss',
          'aria-label': 'Dismiss approved model recommendation',
          disabled: applying,
          onClick: onDismiss,
          children: '\u00d7'
        }),
        errorMessage && jsx('span', {
          className: 'sy-route-status',
          role: 'alert',
          children: errorMessage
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
    let disposed = false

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
      const $modelOffers = sdk.atom({})
      const $modelApplyState = sdk.atom({})
      const runtimeToStored = new Map()
      const storedToRuntimes = new Map()
      const retiredTurns = new Map()
      const seenStarts = new Map()
      const busySessions = new Set()
      const retiredOffers = new Set()
      const offerTimers = new Map()
      const inFlightOffers = new Set()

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

      function readHostAtom(name) {
        const atomRef = sdk.host && sdk.host.state && sdk.host.state[name]
        return atomRef && typeof atomRef.get === 'function' ? atomRef.get() : undefined
      }

      function currentActiveProfile() {
        return normalizeProfile(readHostAtom('profile')) || 'default'
      }

      function currentActiveConnectionId() {
        const raw = readHostAtom('connectionId')
        return typeof raw === 'string' ? sanitizeField(raw, 128) : ''
      }

      function makeOfferKey(connectionId, profile, sessionKey) {
        return `${connectionId || ''}::${profile}::${sessionKey}`
      }

      function markOfferRetired(offerId) {
        if (!offerId) return
        retiredOffers.delete(offerId)
        retiredOffers.add(offerId)
        while (retiredOffers.size > MAX_RETIRED_OFFERS) {
          retiredOffers.delete(retiredOffers.values().next().value)
        }
      }

      function clearOfferTimer(key) {
        const cancel = offerTimers.get(key)
        if (typeof cancel === 'function') {
          offerTimers.delete(key)
          cancel()
        }
      }

      function setOfferApplyState(offerId, nextState) {
        if (!offerId || disposed) return
        const current = $modelApplyState.get() || {}
        const updated = { ...current }
        if (!nextState) {
          if (!Object.hasOwn(updated, offerId)) return
          delete updated[offerId]
        } else {
          updated[offerId] = nextState
          const keys = Object.keys(updated)
          while (keys.length > MAX_MODEL_OFFERS) {
            delete updated[keys.shift()]
          }
        }
        $modelApplyState.set(updated)
      }

      function removeOfferByKey(key, retireId) {
        clearOfferTimer(key)
        const current = $modelOffers.get() || {}
        const existing = Object.hasOwn(current, key) ? current[key] : null
        const idToRetire = retireId || (existing && existing.offerId) || ''
        if (idToRetire) {
          markOfferRetired(idToRetire)
          setOfferApplyState(idToRetire, null)
        }
        if (existing) {
          const next = { ...current }
          delete next[key]
          $modelOffers.set(next)
        }
      }

      function clearOffersForOwnerSession(connectionId, profile, sid, extraAliases, expectedId) {
        const cleanSid = sanitizeField(sid, MAX_SESSION_ID_LEN)
        if (!cleanSid || !profile) return
        const aliases = sessionAliases(cleanSid)
        if (Array.isArray(extraAliases)) {
          for (const extra of extraAliases) {
            const cleanExtra = sanitizeField(extra, MAX_SESSION_ID_LEN)
            if (cleanExtra && !aliases.includes(cleanExtra)) aliases.push(cleanExtra)
          }
        }
        const current = $modelOffers.get() || {}
        let next = null
        for (const alias of aliases) {
          const key = makeOfferKey(connectionId, profile, alias)
          if (!Object.hasOwn(current, key)) continue
          const existing = current[key]
          if (expectedId && existing?.offerId !== expectedId) continue
          clearOfferTimer(key)
          if (existing && existing.offerId) {
            markOfferRetired(existing.offerId)
            setOfferApplyState(existing.offerId, null)
          }
          if (!next) next = { ...current }
          delete next[key]
        }
        if (next) {
          $modelOffers.set(next)
        }
      }

      function scheduleOfferExpiry(key, offerId, expiresAtMs) {
        clearOfferTimer(key)
        const delayMs = expiresAtMs - Date.now()
        if (delayMs <= 0) {
          removeOfferByKey(key, offerId)
          return
        }
        const boundedDelay = Math.min(delayMs, MAX_TIMER_DELAY_MS)
        const onFire = () => {
          offerTimers.delete(key)
          if (disposed) return
          const current = $modelOffers.get() || {}
          const active = Object.hasOwn(current, key) ? current[key] : null
          if (!active || active.offerId !== offerId) return
          if (Date.now() < active.expiresAtMs) {
            scheduleOfferExpiry(key, offerId, active.expiresAtMs)
            return
          }
          removeOfferByKey(key, offerId)
        }
        let cancel
        if (typeof ctx.setTimeout === 'function') {
          cancel = ctx.setTimeout(onFire, boundedDelay)
        } else {
          const timerId = globalThis.setTimeout(onFire, boundedDelay)
          cancel = () => globalThis.clearTimeout(timerId)
        }
        offerTimers.set(key, cancel)
      }

      function recordModelRouteEvent(event) {
        if (disposed || !event || typeof event !== 'object') return
        if (event.replayed === true) return
        const payload = event.payload && typeof event.payload === 'object' ? event.payload : null
        if (!payload) return
        syncFocusedAlias()

        const eventSid = sanitizeField(event.session_id, MAX_SESSION_ID_LEN)
        const payloadSid = sanitizeField(payload.session_id, MAX_SESSION_ID_LEN)
        const sid = eventSid || payloadSid
        if (!sid) return
        if (eventSid && payloadSid && eventSid !== payloadSid) {
          const eventAliases = sessionAliases(eventSid)
          if (!eventAliases.includes(payloadSid)) return
        }

        const eventProfile = normalizeProfile(event.profile)
        const payloadProfile = normalizeProfile(payload.profile)
        if (eventProfile && payloadProfile && eventProfile !== payloadProfile) return
        const ownerProfile = eventProfile || payloadProfile || currentActiveProfile()
        if (!ownerProfile) return
        const ownerConnectionId = sanitizeField(event.connectionId, 128) || currentActiveConnectionId()

        const action = sanitizeField(payload.action, 32)
        if (action === 'clear') {
          let expectedId
          if (payload.reason === 'session_deleted' || Object.hasOwn(payload, 'offer_id')) {
            expectedId = payload.offer_id
            if (typeof expectedId !== 'string' || !OFFER_ID_RE.test(expectedId)) return
            // A delayed offer can arrive after its deletion. Never clear its replacement.
            markOfferRetired(expectedId)
          }
          clearOffersForOwnerSession(ownerConnectionId, ownerProfile, sid, [eventSid, payloadSid], expectedId)
          return
        }
        if (action !== 'offer') return

        const offerId = typeof payload.offer_id === 'string' ? payload.offer_id.trim() : ''
        if (!offerId || !OFFER_ID_RE.test(offerId) || retiredOffers.has(offerId)) return

        const scope = sanitizeField(payload.scope, 32)
        if (scope !== 'session') return

        const model = validateSwitchToken(payload.model, true)
        const provider = validateSwitchToken(payload.provider, false)
        const registryVersion = sanitizeField(payload.registry_version, 128)
        const candidateId = sanitizeField(payload.candidate_id, 128)
        const note = sanitizeField(payload.note, 200)
        const expiresAtMs = parseExpiryMs(payload.expires_at)
        if (!model || !provider || !registryVersion || !Number.isFinite(expiresAtMs) || expiresAtMs <= Date.now()) {
          return
        }

        const canonical = canonicalSessionKey(sid)
        const aliases = sessionAliases(sid)
        const key = makeOfferKey(ownerConnectionId, ownerProfile, canonical)
        const current = $modelOffers.get() || {}
        const next = { ...current }
        for (const alias of aliases) {
          const aliasKey = makeOfferKey(ownerConnectionId, ownerProfile, alias)
          if (Object.hasOwn(next, aliasKey)) {
            clearOfferTimer(aliasKey)
            const prev = next[aliasKey]
            if (prev && prev.offerId && prev.offerId !== offerId) {
              markOfferRetired(prev.offerId)
              setOfferApplyState(prev.offerId, null)
            }
            delete next[aliasKey]
          }
        }
        next[key] = {
          offerKey: key,
          offerId,
          sessionId: canonical,
          ownerProfile,
          ownerConnectionId,
          candidateId,
          model,
          provider,
          registryVersion,
          note,
          expiresAtMs
        }
        const keys = Object.keys(next)
        while (keys.length > MAX_MODEL_OFFERS) {
          const evictedKey = keys.shift()
          clearOfferTimer(evictedKey)
          const evicted = next[evictedKey]
          if (evicted && evicted.offerId) {
            markOfferRetired(evicted.offerId)
            setOfferApplyState(evicted.offerId, null)
          }
          delete next[evictedKey]
        }
        $modelOffers.set(next)
        scheduleOfferExpiry(key, offerId, expiresAtMs)
      }

      function resolveOwnerForComposer(runtimeId, storedId, focusedRuntime, focusedStored, hasFocusedOwnerAtom, focusedOwner, activeProfile, activeConnectionId) {
        const candidates = []
        for (const key of [storedId, runtimeId, ...sessionAliases(storedId), ...sessionAliases(runtimeId)]) {
          if (key && !candidates.includes(key)) candidates.push(key)
        }
        if (hasFocusedOwnerAtom) {
          if ((focusedRuntime || focusedStored) && !candidates.includes(focusedRuntime) && !candidates.includes(focusedStored)) {
            return null
          }
          if (!focusedOwner || typeof focusedOwner !== 'object') {
            return null
          }
          const profile = normalizeProfile(focusedOwner.profile)
          if (!profile) return null
          return {
            profile,
            connectionId: sanitizeField(focusedOwner.connectionId, 128),
            candidates
          }
        }
        const profile = activeProfile || 'default'
        return {
          profile,
          connectionId: activeConnectionId || '',
          candidates
        }
      }

      function matchesActiveGateway(ownerProfile, ownerConnectionId) {
        const activeProfile = currentActiveProfile()
        const activeConnectionId = currentActiveConnectionId()
        if (ownerProfile !== activeProfile) return false
        return ownerConnectionId === activeConnectionId
      }

      async function resolveOwnerRpc(offer) {
        const hostApi = sdk.host
        if (!hostApi) {
          throw new Error('Hermes Desktop host API is unavailable; model unchanged.')
        }
        if (matchesActiveGateway(offer.ownerProfile, offer.ownerConnectionId)) {
          if (typeof hostApi.request !== 'function') {
            throw new Error('Session model switching is unavailable on this Hermes Desktop build; model unchanged.')
          }
          return (method, params) => hostApi.request(method, params)
        }
        if (typeof hostApi.profileRoutes !== 'function' || typeof hostApi.requestProfile !== 'function') {
          throw new Error('Cross-profile session switching is unavailable on this Hermes Desktop build; model unchanged.')
        }
        const routes = await hostApi.profileRoutes()
        const matches = (Array.isArray(routes) ? routes : []).filter(route => {
          if (!route || typeof route !== 'object') return false
          const routeConn = sanitizeField(route.connectionId, 128)
          if (offer.ownerConnectionId && routeConn !== offer.ownerConnectionId) return false
          return (
            normalizeProfile(route.profile) === offer.ownerProfile ||
            normalizeProfile(route.targetProfile) === offer.ownerProfile
          )
        })
        if (matches.length !== 1) {
          throw new Error('Could not resolve a unique gateway route for this session profile; model unchanged.')
        }
        const route = matches[0]
        return (method, params) => hostApi.requestProfile(route, method, params, undefined, { spawnPriority: 'foreground' })
      }

      function isOfferStillCurrent(offer, runtimeId, storedId, initialModel) {
        if (disposed || !offer || retiredOffers.has(offer.offerId)) return false
        if (Date.now() >= offer.expiresAtMs) return false
        const current = $modelOffers.get() || {}
        const active = Object.hasOwn(current, offer.offerKey) ? current[offer.offerKey] : null
        if (!active || active.offerId !== offer.offerId) return false
        const hostState = sdk.host && sdk.host.state
        if (hostState) {
          const focusedOwnerAtom = hostState.focusedSessionOwner
          if (focusedOwnerAtom && typeof focusedOwnerAtom.get === 'function') {
            const focusedOwner = focusedOwnerAtom.get()
            if (!focusedOwner || typeof focusedOwner !== 'object') return false
            if (normalizeProfile(focusedOwner.profile) !== offer.ownerProfile) return false
            const focusedConn = sanitizeField(focusedOwner.connectionId, 128)
            if (offer.ownerConnectionId && focusedConn !== offer.ownerConnectionId) return false
          }
          const focusedRt = sanitizeField(readHostAtom('focusedSessionId'), MAX_SESSION_ID_LEN)
          const focusedSt = sanitizeField(readHostAtom('focusedStoredSessionId'), MAX_SESSION_ID_LEN)
          if (focusedRt || focusedSt) {
            const aliases = [storedId, runtimeId, ...sessionAliases(storedId), ...sessionAliases(runtimeId)].filter(Boolean)
            if (!aliases.includes(focusedRt) && !aliases.includes(focusedSt)) return false
          }
          if (initialModel) {
            const liveModel = sanitizeField(readHostAtom('model'), 256)
            if (liveModel && liveModel !== initialModel) return false
          }
        }
        return true
      }

      function notifyInfo(message) {
        if (sdk.host && typeof sdk.host.notify === 'function') {
          try {
            sdk.host.notify({ kind: 'info', message })
          } catch {}
        }
      }

      function notifyFailure(err, fallback) {
        if (sdk.host && typeof sdk.host.notifyError === 'function') {
          try {
            sdk.host.notifyError(err, fallback)
          } catch {}
        }
      }

      function finalizeOfferApplied(offer, runtimeId, rpc, switchResult) {
        removeOfferByKey(offer.offerKey, offer.offerId)
        if (typeof rpc === 'function') {
          Promise.resolve(
            rpc(MODEL_ROUTE_DISMISS_RPC, {
              session_id: runtimeId,
              offer_id: offer.offerId,
              outcome: 'applied'
            })
          ).catch(() => {})
        }
        const deferred = Boolean(switchResult && switchResult.deferred === true)
        notifyInfo(
          deferred
            ? `Queued session model switch to ${offer.model} (${offer.provider}) for the next turn.`
            : `Switched this session to ${offer.model} (${offer.provider}) for subsequent turns.`
        )
      }

      function verifyBackendAuthorization(auth, offer) {
        const expectedValue = `${offer.model} --provider ${offer.provider} --session`
        if (
          auth &&
          typeof auth === 'object' &&
          auth.ok === true &&
          auth.authorized === true &&
          auth.scope === 'session' &&
          auth.model === offer.model &&
          auth.provider === offer.provider &&
          auth.config_set_value === expectedValue
        ) {
          return { ok: true, value: expectedValue }
        }
        const reason = auth && typeof auth === 'object' ? auth.reason : ''
        const shouldClear = Boolean(auth && typeof auth === 'object' && auth.clear === true)
        return { ok: false, reason, shouldClear }
      }

      async function dismissOffer(offer, runtimeId, storedId) {
        if (!offer) return
        clearOffersForOwnerSession(offer.ownerConnectionId, offer.ownerProfile, offer.sessionId, [runtimeId, storedId])
        markOfferRetired(offer.offerId)
        if (!runtimeId) return
        try {
          const rpc = await resolveOwnerRpc(offer)
          await rpc(MODEL_ROUTE_DISMISS_RPC, {
            session_id: runtimeId,
            offer_id: offer.offerId,
            outcome: 'dismissed'
          })
        } catch {}
      }

      async function applyOffer(offer, runtimeId, storedId) {
        if (disposed || !offer || !runtimeId) return false
        if (inFlightOffers.has(offer.offerId)) return false
        const cleanModel = validateSwitchToken(offer.model, true)
        const cleanProvider = validateSwitchToken(offer.provider, false)
        if (!cleanModel || !cleanProvider) {
          removeOfferByKey(offer.offerKey, offer.offerId)
          return false
        }
        if (Date.now() >= offer.expiresAtMs) {
          removeOfferByKey(offer.offerKey, offer.offerId)
          notifyInfo(AUTH_REFUSAL_MESSAGES.offer_expired)
          return false
        }
        if (!isOfferStillCurrent(offer, runtimeId, storedId, '')) {
          notifyInfo('Approved model recommendation is no longer current for this session; model unchanged.')
          return false
        }

        inFlightOffers.add(offer.offerId)
        setOfferApplyState(offer.offerId, { status: 'applying' })
        try {
          const rpc = await resolveOwnerRpc(offer)
          const authorizeWithBackend = async () => {
            const auth = await rpc(MODEL_ROUTE_AUTHORIZE_RPC, {
              session_id: runtimeId,
              offer_id: offer.offerId,
              model: cleanModel,
              provider: cleanProvider,
              registry_version: offer.registryVersion
            })
            return verifyBackendAuthorization(auth, offer)
          }

          const checked = await authorizeWithBackend()
          if (!checked.ok) {
            const message = refusalMessageFor(checked.reason)
            if (checked.shouldClear) {
              removeOfferByKey(offer.offerKey, offer.offerId)
              notifyInfo(message)
            } else {
              setOfferApplyState(offer.offerId, { status: 'error', message })
            }
            return false
          }

          const initialModel = sanitizeField(readHostAtom('model'), 256)
          const sendSessionSwitch = (confirmExpensiveModel) => rpc('config.set', {
            session_id: runtimeId,
            key: 'model',
            value: checked.value,
            ...(confirmExpensiveModel ? { confirm_expensive_model: true } : {})
          })

          const result = await sendSessionSwitch(false)
          if (result && result.confirm_required === true) {
            if (typeof sdk.surfaceModelSwitchConfirm !== 'function') {
              const message = 'This model requires native confirmation, which is unavailable on this Hermes Desktop build; model unchanged.'
              setOfferApplyState(offer.offerId, { status: 'error', message })
              return false
            }
            const confirmed = await sdk.surfaceModelSwitchConfirm({
              confirmMessage: sanitizeField(result.confirm_message, 500) || undefined,
              failureMessage: 'Could not switch this session model.',
              model: cleanModel,
              isStale: () => !isOfferStillCurrent(offer, runtimeId, storedId, initialModel),
              requestConfirmed: async () => {
                if (!isOfferStillCurrent(offer, runtimeId, storedId, initialModel)) {
                  throw new Error('Approved model recommendation became stale before confirmation; model unchanged.')
                }
                const rechecked = await authorizeWithBackend()
                if (!rechecked.ok) {
                  if (rechecked.shouldClear) {
                    removeOfferByKey(offer.offerKey, offer.offerId)
                  }
                  throw new Error(refusalMessageFor(rechecked.reason))
                }
                const confirmedResult = await sendSessionSwitch(true)
                if (confirmedResult && confirmedResult.ok === false) {
                  throw new Error('Model switch was rejected by Hermes; model unchanged.')
                }
                return confirmedResult
              },
              finish: (confirmedResult) => {
                finalizeOfferApplied(offer, runtimeId, rpc, confirmedResult)
              }
            })
            if (!confirmed && !disposed && !retiredOffers.has(offer.offerId)) {
              setOfferApplyState(offer.offerId, null)
            }
            return Boolean(confirmed)
          }

          if (result && result.ok === false) {
            const message = 'Model switch was rejected by Hermes; model unchanged.'
            setOfferApplyState(offer.offerId, { status: 'error', message })
            return false
          }

          finalizeOfferApplied(offer, runtimeId, rpc, result)
          return true
        } catch (err) {
          const fallback = 'Could not switch this session model; model unchanged.'
          const rawMessage = err && typeof err.message === 'string' ? sanitizeField(err.message, 240) : ''
          const message = rawMessage || fallback
          if (!disposed && !retiredOffers.has(offer.offerId)) {
            setOfferApplyState(offer.offerId, { status: 'error', message })
          }
          notifyFailure(err, fallback)
          return false
        } finally {
          inFlightOffers.delete(offer.offerId)
        }
      }

      subscribeEvent(NOTICE_EVENT, recordNotice)
      subscribeEvent(MODEL_ROUTE_EVENT, recordModelRouteEvent)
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
        disposed = true
        for (const cancel of offerTimers.values()) {
          if (typeof cancel === 'function') cancel()
        }
        offerTimers.clear()
        $notices.set({})
        $modelOffers.set({})
        $modelApplyState.set({})
        runtimeToStored.clear()
        storedToRuntimes.clear()
        retiredTurns.clear()
        retiredOffers.clear()
        seenStarts.clear()
        busySessions.clear()
        inFlightOffers.clear()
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

      function SwitchyardModelRouteBanner() {
        if (disposed) return null
        const session = sdk.useComposerSession() || {}
        const offers = sdk.useValue($modelOffers) || {}
        const applyStates = sdk.useValue($modelApplyState) || {}
        const hostState = sdk.host && sdk.host.state
        const focusedRuntime = hostState && hostState.focusedSessionId && typeof hostState.focusedSessionId.get === 'function'
          ? sanitizeField(sdk.useValue(hostState.focusedSessionId), MAX_SESSION_ID_LEN)
          : ''
        const focusedStored = hostState && hostState.focusedStoredSessionId && typeof hostState.focusedStoredSessionId.get === 'function'
          ? sanitizeField(sdk.useValue(hostState.focusedStoredSessionId), MAX_SESSION_ID_LEN)
          : ''
        const hasFocusedOwnerAtom = Boolean(
          hostState && hostState.focusedSessionOwner && typeof hostState.focusedSessionOwner.get === 'function'
        )
        const focusedOwner = hasFocusedOwnerAtom ? sdk.useValue(hostState.focusedSessionOwner) : undefined
        const activeProfile = hostState && hostState.profile && typeof hostState.profile.get === 'function'
          ? normalizeProfile(sdk.useValue(hostState.profile))
          : ''
        const activeConnectionId = hostState && hostState.connectionId && typeof hostState.connectionId.get === 'function'
          ? sanitizeField(sdk.useValue(hostState.connectionId), 128)
          : ''

        const runtimeId = sanitizeField(session.sessionId, MAX_SESSION_ID_LEN)
        const storedId = sanitizeField(session.storedSessionId, MAX_SESSION_ID_LEN)
        if (!runtimeId) return null

        const resolved = resolveOwnerForComposer(
          runtimeId,
          storedId,
          focusedRuntime,
          focusedStored,
          hasFocusedOwnerAtom,
          focusedOwner,
          activeProfile,
          activeConnectionId
        )
        if (!resolved) return null

        let matchedOffer = null
        for (const candidate of resolved.candidates) {
          const key = makeOfferKey(resolved.connectionId, resolved.profile, candidate)
          if (Object.hasOwn(offers, key)) {
            matchedOffer = offers[key]
            break
          }
        }
        if (!matchedOffer) return null
        if (retiredOffers.has(matchedOffer.offerId) || Date.now() >= matchedOffer.expiresAtMs) {
          Promise.resolve().then(() => {
            if (!disposed) {
              removeOfferByKey(matchedOffer.offerKey, matchedOffer.offerId)
            }
          })
          return null
        }

        const isActiveGw = matchesActiveGateway(matchedOffer.ownerProfile, matchedOffer.ownerConnectionId)
        const canApply = isActiveGw
          ? Boolean(sdk.host && typeof sdk.host.request === 'function')
          : Boolean(sdk.host && typeof sdk.host.profileRoutes === 'function' && typeof sdk.host.requestProfile === 'function')

        return jsx(SwitchyardModelRouteRow, {
          offer: matchedOffer,
          applyState: Object.hasOwn(applyStates, matchedOffer.offerId) ? applyStates[matchedOffer.offerId] : null,
          canApply,
          onApply: canApply ? () => applyOffer(matchedOffer, runtimeId, storedId) : null,
          onDismiss: () => dismissOffer(matchedOffer, runtimeId, storedId)
        })
      }

      ctx.register({
        id: COMPOSER_NOTICE_ID,
        area: composerTop,
        render: () => jsx(SwitchyardComposerNotice, {})
      })
      ctx.register({
        id: MODEL_ROUTE_CONTRIB_ID,
        area: composerTop,
        render: () => jsx(SwitchyardModelRouteBanner, {})
      })
    }

    if (typeof ctx.onDispose === 'function') {
      ctx.onDispose(() => {
        disposed = true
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
