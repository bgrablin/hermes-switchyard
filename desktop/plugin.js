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
const COMPOSER_NOTICE_ID = 'switchyard-composer-notice'
const MAX_SESSIONS = 128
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
    let unsubscribe = null
    let resetNotices = null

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
      resetNotices = () => $notices.set({})

      function dismissNotice(key) {
        const current = $notices.get()
        if (!current || !Object.hasOwn(current, key)) return
        const next = { ...current }
        delete next[key]
        $notices.set(next)
      }

      function recordNotice(event) {
        if (!event || typeof event !== 'object') return
        const payload = event.payload && typeof event.payload === 'object' ? event.payload : null
        if (!payload) return
        const rawSid = typeof event.session_id === 'string' && event.session_id.trim()
          ? event.session_id
          : payload.session_id
        const sid = sanitizeField(rawSid, 256)
        if (!sid) return
        const primary = sanitizeField(payload.primary, 280)
        const detail = sanitizeField(payload.detail, 320)
        const hint = sanitizeField(payload.hint, 48)
        const turnId = sanitizeField(payload.turn_id, 128)
        if (!primary && !detail) return
        const current = $notices.get() || {}
        const next = { ...current }
        delete next[sid]
        next[sid] = { primary, detail, hint, turnId }
        const keys = Object.keys(next)
        while (keys.length > MAX_SESSIONS) {
          delete next[keys.shift()]
        }
        $notices.set(next)
      }

      if (typeof ctx.onEvent === 'function') {
        unsubscribe = ctx.onEvent(NOTICE_EVENT, recordNotice)
      } else if (sdk.host && typeof sdk.host.onEvent === 'function') {
        unsubscribe = sdk.host.onEvent(NOTICE_EVENT, recordNotice)
      }

      function SwitchyardComposerNotice() {
        const session = sdk.useComposerSession() || {}
        const notices = sdk.useValue($notices) || {}
        const storedId = typeof session.storedSessionId === 'string' ? session.storedSessionId.trim() : ''
        const runtimeId = typeof session.sessionId === 'string' ? session.sessionId.trim() : ''
        const matchKey =
          (storedId && Object.hasOwn(notices, storedId) && storedId) ||
          (runtimeId && Object.hasOwn(notices, runtimeId) && runtimeId) ||
          ''
        if (!matchKey) return null
        return jsx(SwitchyardNoticeRow, {
          attrs: notices[matchKey],
          source: '',
          onDismiss: () => dismissNotice(matchKey)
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
        if (typeof unsubscribe === 'function') {
          unsubscribe()
          unsubscribe = null
        }
        if (typeof resetNotices === 'function') {
          resetNotices()
          resetNotices = null
        }
      })
    }
  }
}

export default plugin
