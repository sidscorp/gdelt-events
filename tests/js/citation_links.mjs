import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const elements = new Map();
const element = () => ({
  innerHTML: '', textContent: '', value: '', style: {}, dataset: {},
  classList: { add() {}, remove() {}, toggle() {} },
  addEventListener() {}, setAttribute() {}, querySelector: () => null, querySelectorAll: () => [],
  appendChild() {}, insertBefore() {}, scrollIntoView() {},
});
const get = id => {
  if (!elements.has(id)) elements.set(id, element());
  return elements.get(id);
};
const ctx = vm.createContext({
  state: { q: 'offline fixture' },
  document: { getElementById: get, createElement: element, body: element(),
    addEventListener() {}, querySelector: () => null, querySelectorAll: () => [] },
  window: null,
  location: { search: '' }, localStorage: { getItem: () => null },
  URLSearchParams, AbortController, performance, console,
  addEventListener() {}, matchMedia: () => ({ matches: false }),
  setTimeout() {}, clearTimeout() {}, setInterval() {}, clearInterval() {},
  fetch: () => new Promise(() => {}),
});
ctx.window = ctx;
const src = fs.readFileSync(new URL('../../dashboard/static/js/markdown.js', import.meta.url), 'utf8');
vm.runInContext(src, ctx, { filename: 'markdown.js' });

const render = ({ sources }) => ctx.linkifyCitations(ctx.renderMd('[1]'), sources);
if (process.argv[2]) {
  process.stdout.write(JSON.stringify(JSON.parse(process.argv[2]).map(render)));
} else {
  assert.equal(render({ sources: [{}] }), '<p>[1]</p>');
  assert.equal(render({ sources: [{ link: '/event/42' }] }),
    '<p><sup class="cite"><a href="/event/42" target="_blank" rel="noopener" title="source">1</a></sup></p>');
  assert.equal(render({ sources: [{ link: 'https://ok.example/?a=1&b=2' }] }),
    '<p><sup class="cite"><a href="https://ok.example/?a=1&amp;b=2" target="_blank" rel="noopener" title="source">1</a></sup></p>');
  for (const link of ['javascript:alert(1)', 'https://ok.example/" onmouseover="alert(1)" x="']) {
    assert.equal(render({ sources: [{ link }] }), '<p>[1]</p>');
  }
  console.log('Citation link smoke checks passed');
}
