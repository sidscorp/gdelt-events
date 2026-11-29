import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

process.env.TZ = 'America/New_York';
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..');
const src = fs.readFileSync(path.join(ROOT, 'dashboard', 'static', 'js', 'dashboard.js'), 'utf8');
const start = src.indexOf('const _dailyRecapCache = new Map();');
const end = src.indexOf('// --- Transparency:', start);
assert.ok(start >= 0 && end > start, 'locate the shipped Daily drawer block');
const drawerCode = src.slice(start, end);

class Element {
  constructor(id) {
    this.id = id;
    this.textContent = '';
    this.innerHTML = '';
    this.href = '';
    this.hidden = false;
    this.dataset = {};
    this.attributes = {};
    this.listeners = {};
  }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  getAttribute(name) { return this.attributes[name] ?? null; }
  addEventListener(type, fn) { this.listeners[type] = fn; }
}

const elements = new Map();
for (const id of [
  'dailyRecapToggle', 'dailyRecapPanel', 'dailyRecapTitle', 'dailyRecapSubtitle',
  'dailyRecapFullPage', 'dailyRecapArchive', 'dailyRecapPeriod',
  'dailyRecapGenerated', 'dailyRecapBody',
]) elements.set(id, new Element(id));
elements.get('dailyRecapToggle').setAttribute('aria-expanded', 'false');
elements.get('dailyRecapToggle').setAttribute('aria-controls', 'dailyRecapPanel');
elements.get('dailyRecapPanel').hidden = true;
elements.get('dailyRecapFullPage').hidden = true;

const requests = [];
let mode = 'ok';
const response = (status, value) => ({ ok: status >= 200 && status < 300, status, json: async () => value });
const context = {
  console, Date, Math, JSON, Promise, String, Number, Boolean, Array, Object, RegExp, Error,
  Map, Set, AbortController, URLSearchParams, encodeURIComponent,
  state: { view: 'europe' },
  document: { getElementById: id => elements.get(id) },
  renderMd: text => 'MD:' + text,
  linkifyCitations: (html, sources) => html + ` CITES:${sources.length}`,
  esc: text => String(text).replace(/&/g, '&amp;').replace(/</g, '&lt;'),
  _bfTime: stamp => {
    if (!stamp) return null;
    const d = new Date(String(stamp).replace(' ', 'T') + 'Z');
    return isNaN(d.getTime()) ? null : d;
  },
  fetch: async (url, options = {}) => {
    requests.push({ url: String(url), options });
    if (mode === 'error') throw new Error('simulated read failure');
    if (!String(url).startsWith('/api/daily_archive')) {
      const view = new URLSearchParams(String(url).split('?')[1]).get('view') || '';
      return response(200, {
        recap_date: '2026-11-24', period: '2026-11-24 00:00–23:59 UTC',
        generated_at: '2026-11-25 01:30:00', article_count: 2,
        briefing: `## ${view || 'Global'} — Daily Recap, 2026-11-24\n\nA cited day [1]`,
        sources: [{ n: 1, link: 'https://example.test/story' }],
      });
    }
    if (mode === 'empty') return response(200, { recaps: [] });
    const view = new URLSearchParams(String(url).split('?')[1]).get('view') || '';
    return response(200, { recaps: [{
      recap_date: '2026-11-24', article_count: 2,
      href: '/daily/2026-11-24' + (view ? '?view=' + encodeURIComponent(view) : ''),
    }] });
  },
};
context.window = context;
vm.createContext(context);
vm.runInContext(drawerCode, context, { filename: 'dashboard-daily-drawer.js' });
vm.runInContext('initDailyRecapDrawer()', context);
const el = id => elements.get(id);
assert.match(el('dailyRecapTitle').textContent, /^Daily Recap — \d{4}-\d{2}-\d{2}$/);
assert.equal(el('dailyRecapPanel').hidden, true);

await vm.runInContext('toggleDailyRecap()', context);
assert.equal(requests.length, 2);
assert.equal(requests[0].url, '/api/daily_archive?limit=1&view=europe');
assert.equal(requests[1].url, '/api/daily?date=2026-11-24&view=europe');
for (const req of requests) assert.equal((req.options.method || 'GET').toUpperCase(), 'GET');
assert.equal(el('dailyRecapToggle').getAttribute('aria-expanded'), 'true');
assert.equal(el('dailyRecapPanel').hidden, false);
assert.equal(el('dailyRecapFullPage').href, '/daily/2026-11-24?view=europe');
assert.equal(el('dailyRecapArchive').href, '/daily?view=europe');
assert.equal(el('dailyRecapPeriod').textContent, 'Coverage: 2026-11-24 00:00–23:59 UTC');
assert.match(el('dailyRecapBody').innerHTML, /europe.*CITES:1/is);
assert.match(el('dailyRecapGenerated').textContent, /20:30 EST/);
assert.match(el('dailyRecapSubtitle').textContent, /2 stories/);

await vm.runInContext('toggleDailyRecap()', context);
assert.equal(el('dailyRecapPanel').hidden, true);
assert.equal(/europe/i.test(el('dailyRecapBody').innerHTML), true, 'collapse preserves the current recap');
await vm.runInContext('toggleDailyRecap()', context);
const cachedRequests = requests.length;
const localZone = /20:30 EST/.test(el('dailyRecapGenerated').textContent) ? 'EST' : '';
assert.equal(cachedRequests, 2, 'cache serves collapse/reopen without new GETs');

context.state.view = 'asia';
vm.runInContext('resetDailyRecapDrawer()', context);
const viewSwitchCleared = el('dailyRecapPanel').hidden === true &&
  el('dailyRecapToggle').getAttribute('aria-expanded') === 'false' &&
  el('dailyRecapBody').innerHTML === '';
assert.equal(viewSwitchCleared, true);
assert.equal(el('dailyRecapArchive').href, '/daily?view=asia');
await vm.runInContext('toggleDailyRecap()', context);
assert.match(el('dailyRecapBody').innerHTML, /asia/);
assert.doesNotMatch(el('dailyRecapBody').innerHTML, /europe/i);
assert.equal(requests.at(-2).url.includes('view=asia'), true);

mode = 'empty';
context.state.view = '';
vm.runInContext('resetDailyRecapDrawer()', context);
await vm.runInContext('toggleDailyRecap()', context);
assert.match(el('dailyRecapSubtitle').textContent, /no recap yet/);
assert.match(el('dailyRecapBody').innerHTML, /No canonical Daily Recap/);
await vm.runInContext('toggleDailyRecap()', context);
mode = 'error';
await vm.runInContext('toggleDailyRecap()', context);
assert.match(el('dailyRecapSubtitle').textContent, /unavailable/);
assert.match(el('dailyRecapBody').innerHTML, /could not be loaded.*Collapse and reopen to retry/s);

process.stdout.write(JSON.stringify({
  requests: cachedRequests,
  local_zone: localZone,
  view_switch_cleared: viewSwitchCleared,
}));
