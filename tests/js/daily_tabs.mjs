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
assert.ok(start >= 0 && end > start, 'locate the shipped Daily tab block');
const tabCode = src.slice(start, end);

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
  focus() { focused = this; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  getAttribute(name) { return this.attributes[name] ?? null; }
  addEventListener(type, fn) { this.listeners[type] = fn; }
}

let focused;
const elements = new Map();
for (const id of [
  'briefingTabs', 'latestTab', 'briefingPanel', 'dailyRecapTab', 'dailyRecapPanel', 'dailyRecapSubtitle',
  'dailyRecapFullPage', 'dailyRecapArchive', 'dailyRecapPeriod',
  'dailyRecapGenerated', 'dailyRecapBody', 'dailyRecapNotice',
]) elements.set(id, new Element(id));
elements.get('dailyRecapNotice').hidden = true;
elements.get('dailyRecapTab').setAttribute('aria-selected', 'false');
elements.get('dailyRecapTab').setAttribute('aria-controls', 'dailyRecapPanel');
elements.get('dailyRecapPanel').hidden = true;
elements.get('dailyRecapFullPage').hidden = true;

const requests = [];
let mode = 'ok';
const response = (status, value) => ({ ok: status >= 200 && status < 300, status, json: async () => value });
const context = {
  console, Date, Math, JSON, Promise, String, Number, Boolean, Array, Object, RegExp, Error,
  Map, Set, AbortController, URLSearchParams, encodeURIComponent,
  state: { view: 'europe' },
  viewsById: { europe: { name: 'Europe' }, asia: { name: 'Asia' } },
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
        next_prewarm_at: '2026-11-25 05:00:00',
        briefing: `## ${view || 'Global'} — Daily Recap, 2026-11-24\n\nA cited day [1]`,
        sources: [{ n: 1, link: 'https://example.test/story' }],
      });
    }
    if (mode === 'empty') return response(200, { recaps: [] });
    const view = new URLSearchParams(String(url).split('?')[1]).get('view');
    if (view === null) {
      // The unfiltered archive's newest date only has a Europe recap.
      return response(200, { recaps: [{
        view: 'europe', recap_date: '2026-11-25', href: '/daily/2026-11-25?view=europe',
      }] });
    }
    return response(200, { recaps: [{
      view, recap_date: '2026-11-24', article_count: 2,
      href: '/daily/2026-11-24' + (view ? '?view=' + encodeURIComponent(view) : ''),
    }] });
  },
};
context.window = context;
vm.createContext(context);
vm.runInContext(tabCode, context, { filename: 'dashboard-briefing-tabs.js' });
const title = src.slice(src.indexOf('function syncPageTitle()'), src.indexOf('function syncFeedControls()'));
vm.runInContext(title + 'initBriefingTabs()', context);
const el = id => elements.get(id);
const latest = el('latestTab');
const daily = el('dailyRecapTab');
assert.equal(el('dailyRecapPanel').hidden, true);
latest.focus();
for (const [key, target] of [['ArrowRight', daily], ['Home', latest], ['End', daily], ['ArrowLeft', latest]]) {
  el('briefingTabs').listeners.keydown({ key, target: focused, preventDefault() {} });
  assert.equal(focused, target);
}
assert.equal(requests.length, 0, 'moving focus must not load a recap');
await daily.listeners.click();
assert.equal(el('briefingPanel').hidden, true);
assert.equal(latest.tabIndex, -1);
assert.equal(daily.tabIndex, 0);
assert.equal(context.document.title, 'Daily Recap · Europe — GDELT Monitor');
assert.equal(requests.length, 2);
assert.equal(requests[0].url, '/api/daily_archive?limit=1&view=europe');
assert.equal(requests[1].url, '/api/daily?date=2026-11-24&view=europe');
for (const req of requests) assert.equal((req.options.method || 'GET').toUpperCase(), 'GET');
assert.equal(el('dailyRecapTab').getAttribute('aria-selected'), 'true');
assert.equal(el('dailyRecapPanel').hidden, false);
assert.equal(el('dailyRecapFullPage').href, '/daily/2026-11-24?view=europe');
assert.equal(el('dailyRecapArchive').href, '/daily?view=europe');
assert.equal(el('dailyRecapPeriod').textContent, 'Coverage: 2026-11-24 00:00–23:59 UTC');
assert.match(el('dailyRecapBody').innerHTML, /europe.*CITES:1/is);
assert.match(el('dailyRecapGenerated').textContent, /20:30 EST/);
assert.match(el('dailyRecapSubtitle').textContent, /2 stories/);
assert.equal(el('dailyRecapNotice').hidden, false, 'older than the previous UTC day shows the pending note');
assert.match(el('dailyRecapNotice').textContent, /still pending.*next scheduled update.*00:00 EST/);

latest.listeners.click();
assert.equal(el('dailyRecapPanel').hidden, true);
assert.equal(el('briefingPanel').hidden, false);
assert.equal(context.document.title, 'Europe — GDELT Monitor');
assert.equal(latest.tabIndex, 0);
assert.equal(daily.tabIndex, -1);
assert.equal(/europe/i.test(el('dailyRecapBody').innerHTML), true, 'collapse preserves the current recap');
await daily.listeners.click();
const cachedRequests = requests.length;
const localZone = /20:30 EST/.test(el('dailyRecapGenerated').textContent) ? 'EST' : '';
assert.equal(cachedRequests, 2, 'cache serves collapse/reopen without new GETs');

context.state.view = 'asia';
vm.runInContext('resetDailyRecap()', context);
const viewSwitchCleared = el('dailyRecapPanel').hidden === true &&
  el('dailyRecapTab').getAttribute('aria-selected') === 'false' &&
  el('dailyRecapBody').innerHTML === '';
assert.equal(viewSwitchCleared, true);
assert.equal(el('dailyRecapNotice').hidden, true, 'reset clears the pending note');
assert.equal(context.document.title, 'Asia — GDELT Monitor');
assert.equal(el('dailyRecapArchive').href, '/daily?view=asia');
await daily.listeners.click();
assert.match(el('dailyRecapBody').innerHTML, /asia/);
assert.doesNotMatch(el('dailyRecapBody').innerHTML, /europe/i);
assert.equal(requests.at(-2).url.includes('view=asia'), true);

mode = 'empty';
context.state.view = '';
vm.runInContext('resetDailyRecap()', context);
await daily.listeners.click();
assert.match(el('dailyRecapSubtitle').textContent, /no recap yet/);
assert.equal(context.document.title, 'Daily Recap — GDELT Monitor');
assert.match(el('dailyRecapBody').innerHTML, /no Daily Recap/);
assert.equal(el('dailyRecapNotice').hidden, false);
assert.match(el('dailyRecapNotice').textContent, /still pending.*next scheduled update/);
latest.listeners.click();
assert.equal(context.document.title, 'World news — GDELT Monitor');
mode = 'error';
await daily.listeners.click();
assert.match(el('dailyRecapSubtitle').textContent, /unavailable/);
assert.match(el('dailyRecapBody').innerHTML, /could not be loaded.*Select Daily Recap again to retry/s);

mode = 'ok';
await daily.listeners.click();
assert.equal(requests.at(-2).url, '/api/daily_archive?limit=1&view=');
assert.equal(requests.at(-1).url, '/api/daily?date=2026-11-24');
assert.equal(el('dailyRecapFullPage').href, '/daily/2026-11-24');
assert.equal(el('dailyRecapArchive').href, '/daily?view=');
assert.match(el('dailyRecapBody').innerHTML, /Global.*CITES:1/is);
assert.equal(el('dailyRecapNotice').hidden, false);
assert.match(el('dailyRecapNotice').textContent, /still pending.*next scheduled update/);

process.stdout.write(JSON.stringify({
  requests: cachedRequests,
  local_zone: localZone,
  view_switch_cleared: viewSwitchCleared,
}));
