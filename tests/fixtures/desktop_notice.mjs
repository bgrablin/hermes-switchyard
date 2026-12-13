// Exercise the shipped ES module offline, with just the host APIs used by the notice.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createContext, SourceTextModule, SyntheticModule } from 'node:vm'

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
const imports = new Map([
  ['@hermes/plugin-sdk', { TRANSCRIPT_DIRECTIVE_AREA: 'fixture.directives' }],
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

let directive, dispose
plugin.namespace.default.register({
  register(value) { directive = value },
  onDispose(callback) { dispose = callback }
})
assert.equal(directive.area, 'fixture.directives')
assert.equal(directive.data.name, process.argv[2])
assert.equal(styles.size, 1)
const [style] = styles.values()
assert.equal(style.tag, 'style')
assert.match(style.textContent, /@container sy-notice/)
assert.match(style.textContent, /prefers-reduced-motion: reduce/)
assert.match(style.textContent, /forced-colors: active/)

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
dispose()
assert.equal(styles.size, 0)
