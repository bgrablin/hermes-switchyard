/* Hermes Switchyard — Desktop & Web UI inline activity notice renderer.
 *
 * Claims the `switchyard-notice` transcript directive for display-only cards
 * posted via `ctx.post_card` (`conversation.cards`). Uses a teal -> cyan ->
 * warm amber-copper gradient and a rail-switch glyph so verified Switchyard
 * rows stand apart from both assistant prose and Hermes's Self-improvement
 * review rows (brain icon, gold -> rose -> lavender).
 */
import * as sdk from '@hermes/plugin-sdk'
import { jsx, jsxs } from 'react/jsx-runtime'

const STYLE_ID = 'hermes-switchyard-notice-style'
const DIRECTIVE_NAME = 'switchyard-notice'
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
  display: flex;
  width: 100%;
  min-width: 0;
  max-width: 100%;
  align-items: flex-start;
  gap: 0.375rem;
  padding: 0.125rem 0;
  font-size: 0.8125rem;
  line-height: var(--conversation-line-height, 1.375rem);
  animation: sy-notice-reveal 360ms cubic-bezier(0.2, 0.8, 0.2, 1) both;
}

.sy-notice-glyph {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 0.875rem;
  height: var(--conversation-line-height, 1.375rem);
  flex-shrink: 0;
  color: color-mix(in srgb, var(--ui-cyan, #22d3ee) 72%, #2dd4bf);
  filter: drop-shadow(0 0 0.26rem color-mix(in srgb, var(--ui-cyan, #22d3ee) 40%, transparent));
}

.sy-notice-title {
  flex-shrink: 0;
  font-weight: 600;
  letter-spacing: -0.005em;
  background-image: linear-gradient(
    105deg,
    color-mix(in srgb, var(--ui-cyan, #2dd4bf) 75%, #14b8a6) 0%,
    color-mix(in srgb, var(--ui-cyan, #38bdf8) 78%, var(--ui-green, #34d399)) 38%,
    color-mix(in srgb, var(--ui-orange, #f59e0b) 82%, #fb923c) 72%,
    color-mix(in srgb, var(--ui-cyan, #2dd4bf) 75%, #14b8a6) 100%
  );
  background-size: 200% 100%;
  background-position: 0% 50%;
  -webkit-background-clip: text;
  background-clip: text;
  color: transparent;
  animation: sy-notice-sheen 900ms cubic-bezier(0.2, 0.8, 0.2, 1) 1;
}

.sy-notice-body {
  min-width: 0;
  overflow-wrap: anywhere;
  color: color-mix(in srgb, var(--ui-cyan, #38bdf8) 44%, var(--ui-text-tertiary, #94a3b8));
}

.sy-notice-primary {
  font-weight: 500;
  color: color-mix(in srgb, var(--ui-cyan, #67e8f9) 56%, var(--ui-text-secondary, #cbd5e1));
}

.sy-notice-sep {
  opacity: 0.55;
  padding: 0 0.28rem;
}

.sy-notice-hint {
  opacity: 0.72;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 0.75rem;
}

:root:not(.dark) .sy-notice-glyph {
  color: color-mix(in srgb, var(--ui-cyan, #0891b2) 76%, #0f766e);
  filter: drop-shadow(0 0 0.2rem color-mix(in srgb, var(--ui-cyan, #0891b2) 24%, transparent));
}

:root:not(.dark) .sy-notice-title {
  background-image: linear-gradient(
    105deg,
    color-mix(in srgb, var(--ui-cyan, #0f766e) 65%, #0d9488) 0%,
    color-mix(in srgb, var(--ui-cyan, #0284c7) 75%, #0e7490) 38%,
    color-mix(in srgb, var(--ui-orange, #d97706) 85%, #c2410c) 72%,
    color-mix(in srgb, var(--ui-cyan, #0f766e) 65%, #0d9488) 100%
  );
}

:root:not(.dark) .sy-notice-body {
  color: color-mix(in srgb, var(--ui-cyan, #0e7490) 46%, var(--ui-text-tertiary, #475569));
}

:root:not(.dark) .sy-notice-primary {
  color: color-mix(in srgb, var(--ui-cyan, #0f766e) 60%, var(--ui-text-secondary, #334155));
}

@media (prefers-reduced-motion: reduce) {
  .sy-notice-row,
  .sy-notice-title {
    animation: none;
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
        fill: 'var(--ui-orange, #f59e0b)'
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

export function SwitchyardNoticeRow({ attrs, source }) {
  // Only render styled cards from verified ctx.post_card system rows (Hermes
  // passes source === '' for ClaimedDirective). Prose `::switchyard-notice{...}`
  // from model output keeps its literal source text so it cannot spoof a card.
  if (typeof source === 'string' && source.length > 0) {
    return source
  }
  const safe = attrs && typeof attrs === 'object' ? attrs : {}
  const primary = sanitizeField(safe.primary, 280)
  const detail = sanitizeField(safe.detail, 320)
  const hint = sanitizeField(safe.hint, 48)
  if (!primary && !detail) {
    return null
  }
  const bodyChildren = []
  if (primary) {
    bodyChildren.push(jsx('span', { className: 'sy-notice-primary', children: primary }, 'p'))
  }
  if (detail) {
    if (bodyChildren.length) {
      bodyChildren.push(jsx('span', { className: 'sy-notice-sep', 'aria-hidden': 'true', children: '\u00b7' }, 's1'))
    }
    bodyChildren.push(jsx('span', { children: detail }, 'd'))
  }
  if (hint) {
    if (bodyChildren.length) {
      bodyChildren.push(jsx('span', { className: 'sy-notice-sep', 'aria-hidden': 'true', children: '\u00b7' }, 's2'))
    }
    bodyChildren.push(jsx('span', { className: 'sy-notice-hint', children: hint }, 'h'))
  }
  return jsxs('div', {
    className: 'sy-notice-row',
    role: 'status',
    'aria-label': `Switchyard: ${[primary, detail].filter(Boolean).join(' \u00b7 ')}`,
    children: [
      jsx('span', { className: 'sy-notice-glyph', children: jsx(RailSwitchGlyph, {}) }),
      jsx('span', { className: 'sy-notice-title', children: 'Switchyard' }),
      jsx('span', { className: 'sy-notice-body', children: bodyChildren })
    ]
  })
}

const plugin = {
  id: 'hermes-switchyard',
  name: 'Hermes Switchyard',
  description: 'Inline gradient activity notices for verified Hermes Switchyard turns.',
  register(ctx) {
    const removeStyle = ensureStyleTag()
    if (typeof ctx.onDispose === 'function') {
      ctx.onDispose(removeStyle)
    }
    const area = sdk.TRANSCRIPT_DIRECTIVE_AREA || 'transcript.directives'
    ctx.register({
      id: DIRECTIVE_NAME,
      area,
      data: {
        name: DIRECTIVE_NAME,
        render: (props) => jsx(SwitchyardNoticeRow, props)
      }
    })
  }
}

export default plugin
