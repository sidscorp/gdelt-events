import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const elements = new Map();
const appended = [];
const element = () => ({
  innerHTML: '', textContent: '', value: '', style: {}, dataset: {},
  classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
  addEventListener() {}, setAttribute() {}, showModal() {}, querySelector: () => null, querySelectorAll: () => [],
  appendChild: node => appended.push(node),
});
const get = id => {
  if (id === 'sourceArticles') return null;
  if (!elements.has(id)) elements.set(id, element());
  if (id === 'clockTz') elements.get(id).value = 'UTC';
  return elements.get(id);
};
let sources;
let meta;
const ctx = vm.createContext({
  document: { getElementById: get, createElement: element, body: element(),
    addEventListener() {}, querySelector: () => null, querySelectorAll: () => [] },
  location: { search: '' }, localStorage: { getItem: () => null },
  URLSearchParams, AbortController, performance, console,
  addEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {} }),
  setTimeout() {}, clearTimeout() {}, setInterval() {}, clearInterval() {},
  fetch: url => url.startsWith('/api/briefing_meta?')
    ? Promise.resolve({ ok: true, json: async () => ({ sources, meta }) })
    : new Promise(() => {}),
});
ctx.window = ctx;
for (const script of ['dashboard.js', 'markdown.js']) {
  const file = new URL(`../../dashboard/static/js/${script}`, import.meta.url);
  vm.runInContext(fs.readFileSync(file, 'utf8'), ctx, { filename: script });
}

async function render(input) {
  sources = input;
  ctx.setBriefingCoverage(sources);
  await ctx.showBriefingInfo();
  return {
    coverage: get('briefingCoverage').innerHTML,
    candidateRows: appended.at(-1).innerHTML.match(/<table[^>]*>(.*?)<\/table>/s)[1],
    inline: ctx.linkifyCitations('[1]', sources),
  };
}

// Cached briefings can predate model, schedule and coverage metadata.
await render([]);
assert.doesNotMatch(appended.at(-1).innerHTML, /three hours|72 hours|refresh the briefing/i);
meta = {
  model: 'gateway/models/fixture-writer', cache_ttl_s: 21600, window_hours: 72,
  widened: true, baseline_kind: 'headlines', delta_mode: 'since',
  baseline_generated_at: '2026-12-01 07:00:00', fulltext: {},
};
await render([]);
const dialog = appended.at(-1).innerHTML;
assert.match(dialog, /fixture-writer/);
assert.doesNotMatch(dialog, /gateway\/models|candidate cut-off|refresh the briefing/i);
assert.match(dialog, /6 hours/);
assert.match(dialog, /72 hours/);
assert.match(dialog, /headlines/i);
assert.match(dialog, /Dec 1, (2026, )?07:00 UTC/);
assert.match(dialog, /publisher text/i);

if (process.argv[2]) {
  const output = [];
  for (const input of JSON.parse(process.argv[2])) {
    try {
      output.push(await render(input));
    } catch (error) {
      output.push({ error: error.message });
    }
  }
  process.stdout.write(JSON.stringify(output));
} else {
  const missing = await render([{ title: 'No link' }]);
  assert.ok(!missing.coverage.includes('<a href='));
  assert.ok(missing.candidateRows.includes('<td>No link</td>'), 'missing destination is plain text');
  const safe = await render([{ link: '/event/42?a=1&b=2', title: 'A & B' }]);
  const anchor = '<a href="/event/42?a=1&amp;b=2" target="_blank" rel="noopener">A &amp; B</a>';
  assert.ok(safe.coverage.includes(anchor));
  assert.ok(safe.candidateRows.includes(anchor));
  const member = (url, title) => ({ url, title, outlet: 'Wire' });
  const story = { chosen: true, title: 'S', change_url: 'https://new.test/a', latest_coverage: [
    member('https://new.test/a', 'Proof'), member('https://old.test/b', 'Older')] };
  ctx.setBriefingCoverage([story], true);
  let html = get('briefingCoverage').innerHTML;
  assert.ok(html.includes('<strong>Update source:</strong> <a href="https://new.test/a" target="_blank" rel="noopener">Proof</a>'));
  assert.ok(html.includes('<li><a href="https://old.test/b" target="_blank" rel="noopener">Older</a>'));
  assert.ok(html.includes('1 selected') && html.includes('Earlier coverage') && !/Deterministic/.test(html));
  ctx.setBriefingCoverage([{ ...story, change_url: 'javascript:alert(1)',
    latest_coverage: [member('javascript:alert(1)', 'Bad')] }]);
  html = get('briefingCoverage').innerHTML;
  assert.ok(html.includes('<strong>Update source:</strong> Bad') && !html.includes('javascript:'));
  ctx.setBriefingCoverage([{ title: 'Passed over' }], true);
  assert.ok(get('briefingCoverage').innerHTML.includes('No stories selected'));
  console.log('Source-list link smoke checks passed');
}
