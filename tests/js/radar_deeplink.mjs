import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..');
const src = fs.readFileSync(path.join(ROOT, 'dashboard', 'static', 'js', 'dashboard.js'), 'utf8');

const tabStart = src.indexOf('const _dailyRecapCache = new Map();');
const tabEnd = src.indexOf('// --- Transparency:', tabStart);
const radarStart = src.indexOf('function syncPageTitle()');
const radarEnd = src.indexOf('async function fetchArticles()', radarStart);
assert.ok(tabStart >= 0 && tabEnd > tabStart, 'locate tab block');
assert.ok(radarStart >= 0 && radarEnd > radarStart, 'locate radar + syncFeedControls block');

class ClassList {
  constructor() { this.values = new Set(); }
  contains(n) { return this.values.has(n); }
  toggle(n, force) {
    const on = force === undefined ? !this.values.has(n) : !!force;
    if (on) this.values.add(n); else this.values.delete(n);
    return on;
  }
}

function makeEl(id, tag = 'div') {
  const attrs = {};
  const listeners = {};
  const children = [];
  let _innerHTML = '';
  return {
    id,
    tagName: tag.toUpperCase(),
    attrs, listeners, children,
    classList: new ClassList(),
    className: '',
    textContent: '',
    hidden: false,
    tabIndex: 0,
    href: '',
    dataset: {},
    style: { display: '' },
    get innerHTML() { return _innerHTML; },
    set innerHTML(v) { _innerHTML = v; if (v === '') children.length = 0; },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return attrs[k] ?? null; },
    addEventListener(type, fn) { listeners[type] = fn; },
    appendChild(c) { children.push(c); return c; },
    focus() {},
  };
}

function createHarness(initialHref, initialView = '') {
  const els = new Map();
  for (const id of [
    'briefingTabs', 'latestTab', 'radarTab', 'dailyRecapTab', 'radarTeaser',
    'briefingPanel', 'radarPanel', 'dailyRecapPanel',
    'dailyRecapSubtitle', 'dailyRecapFullPage', 'dailyRecapArchive',
    'dailyRecapPeriod', 'dailyRecapGenerated', 'dailyRecapBody', 'dailyRecapNotice',
    'dailyRecapTabDate', 'radarTabCount', 'radarAge', 'radarTopicName',
    'radarList', 'radarEmpty', 'radarFoot', 'radarPilot',
    'topicMenu', 'moreFiltersDot', 'currentTopic', 'clearTopic',
    'countWindow', 'selectedRegion',
  ]) els.set(id, makeEl(id));

  els.get('radarPilot').dataset.views = JSON.stringify(['', 'public-health', 'semiconductors']);
  els.get('radarPanel').hidden = true;
  els.get('dailyRecapPanel').hidden = true;
  els.get('dailyRecapNotice').hidden = true;

  let curUrl = new URL(initialHref);
  const historyCalls = [];
  const historyObj = {
    state: { marker: 'keep-me' },
    replaceState(st, _title, nextUrl) {
      historyCalls.push({ op: 'replaceState', state: st, href: String(nextUrl) });
      curUrl = new URL(String(nextUrl), curUrl);
      historyObj.state = st;
    },
    pushState(st, _title, nextUrl) {
      historyCalls.push({ op: 'pushState', state: st, href: String(nextUrl) });
      curUrl = new URL(String(nextUrl), curUrl);
      historyObj.state = st;
    },
  };
  const locationObj = {
    get href() { return curUrl.href; },
    get search() { return curUrl.search; },
    get hash() { return curUrl.hash; },
    setHref(href) { curUrl = new URL(href); },
  };

  const radarRequests = [];
  const fetchImpl = async (url) => {
    const s = String(url);
    if (s.startsWith('/api/radar')) {
      radarRequests.push(s);
      return {
        ok: true,
        json: async () => ({
          mode: 'editorial',
          generated_at: '2026-12-26 11:00:00',
          picks: [{ title: 'Pick 1', why: 'Why 1', url: '/event/c1', outlet: 'Wire', estimated_original_reports: 2 }],
        }),
      };
    }
    return { ok: true, json: async () => ({ recaps: [] }) };
  };

  const ctx = {
    console, Date, Math, JSON, Promise, String, Number, Boolean, Array, Object, RegExp, Error,
    Map, Set, AbortController, URL, URLSearchParams, encodeURIComponent,
    state: { view: initialView, hours: '24' },
    viewsById: {
      'public-health': { id: 'public-health', name: 'Public Health' },
      'semiconductors': { id: 'semiconductors', name: 'Semiconductors' },
      'custom-1': { id: 'custom-1', name: 'Custom Pill', custom: true },
    },
    location: locationObj,
    history: historyObj,
    scrollY: 0,
    scrollTo() {},
    document: {
      title: 'World news — GDELT Monitor',
      getElementById: id => els.get(id) || null,
      createElement: tag => makeEl('', tag),
      querySelectorAll: () => [],
    },
    fetch: fetchImpl,
    hasMoreFilters: () => false,
    hoursLabel: h => `${h}h`,
    _viewLabel: () => (ctx.state.view && ctx.viewsById[ctx.state.view] ? ctx.viewsById[ctx.state.view].name : 'All topics'),
    renderMd: t => t,
    linkifyCitations: h => h,
    esc: t => String(t),
    _bfTime: () => null,
  };
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext(src.slice(tabStart, tabEnd), ctx);
  vm.runInContext(src.slice(radarStart, radarEnd), ctx);
  ctx.initBriefingTabs();
  return { ctx, els, historyCalls, locationObj, historyObj, radarRequests };
}

// 1. Cold load `/?tab=radar` opens Radar, fires exactly ONE /api/radar request,
//    and survives background Now snapshot display changes.
{
  const h = createHarness('https://gdeltmonitor.com/?tab=radar', '');
  h.ctx.restoreBriefingTab();
  h.ctx.syncFeedControls();
  await new Promise(r => setImmediate(r));
  assert.equal(h.els.get('radarTab').getAttribute('aria-selected'), 'true');
  assert.equal(h.els.get('latestTab').getAttribute('aria-selected'), 'false');
  assert.equal(h.els.get('radarPanel').hidden, false);
  assert.equal(h.els.get('briefingPanel').hidden, true);
  assert.equal(h.radarRequests.length, 1);
  assert.equal(h.radarRequests[0], '/api/radar?view=');
  assert.equal(h.historyCalls.length, 0, 'valid ?tab=radar needs no history write');
  assert.equal(h.ctx.document.title, 'Under the Radar — GDELT Monitor');

  // Simulate background fetchBriefing/restoreNowSnapshot setting display='' + fetchViews sync
  h.els.get('briefingPanel').style.display = '';
  h.ctx.syncFeedControls();
  assert.equal(h.els.get('briefingPanel').hidden, true, 'Main Stories stays hidden after Now finishes');
  assert.equal(h.els.get('radarPanel').hidden, false);
  assert.equal(h.radarRequests.length, 1, 'second syncFeedControls must not duplicate /api/radar');
}

// 2. Topic deep link `/?view=public-health&tab=radar`
{
  const h = createHarness('https://gdeltmonitor.com/?view=public-health&tab=radar', 'public-health');
  h.ctx.restoreBriefingTab();
  h.ctx.syncFeedControls();
  await new Promise(r => setImmediate(r));
  assert.equal(h.els.get('radarPanel').hidden, false);
  assert.equal(h.els.get('briefingPanel').hidden, true);
  assert.equal(h.radarRequests.length, 1);
  assert.equal(h.radarRequests[0], '/api/radar?view=public-health');
  assert.equal(h.ctx.document.title, 'Under the Radar · Public Health — GDELT Monitor');
  assert.equal(h.els.get('radarTopicName').textContent, 'Public Health');
}

// 3. Explicit tab changes preserve unrelated params, hash, and history.state via replaceState
{
  const h = createHarness('https://gdeltmonitor.com/?view=public-health&utm_source=bsky#section1', 'public-health');
  h.ctx.restoreBriefingTab();
  h.ctx.syncFeedControls();
  await new Promise(r => setImmediate(r));
  assert.equal(h.els.get('briefingPanel').hidden, false);
  assert.equal(h.historyCalls.length, 0);

  // Switch to Radar via tab click
  h.els.get('radarTab').listeners.click();
  assert.equal(h.locationObj.href, 'https://gdeltmonitor.com/?view=public-health&utm_source=bsky&tab=radar#section1');
  assert.equal(h.historyCalls.length, 1);
  assert.deepEqual(h.historyCalls[0].state, { marker: 'keep-me' });
  assert.equal(h.radarRequests.length, 1, 'already loaded view is not refetched on tab click');

  // Clicking Radar again is a no-op on history
  h.els.get('radarTab').listeners.click();
  assert.equal(h.historyCalls.length, 1);

  // Switch to Daily Recap removes only `tab`
  await h.els.get('dailyRecapTab').listeners.click();
  assert.equal(h.locationObj.href, 'https://gdeltmonitor.com/?view=public-health&utm_source=bsky#section1');
  assert.equal(h.historyCalls.length, 2);
  assert.deepEqual(h.historyCalls[1].state, { marker: 'keep-me' });

  // Switch back to Main Stories (already no tab param -> no extra replaceState)
  h.els.get('latestTab').listeners.click();
  assert.equal(h.historyCalls.length, 2);

  // Click Main Stories teaser -> opens Radar and sets tab=radar
  h.els.get('radarTeaser').listeners.click();
  assert.equal(h.locationObj.href, 'https://gdeltmonitor.com/?view=public-health&utm_source=bsky&tab=radar#section1');
  assert.equal(h.historyCalls.length, 3);
}

// 4. Unsupported views and invalid `tab` fall back to Main Stories and drop `tab` cleanly
for (const [href, view] of [
  ['https://gdeltmonitor.com/?view=custom-1&tab=radar&foo=1#h', 'custom-1'],
  ['https://gdeltmonitor.com/?view=nonexistent&tab=radar&foo=1#h', ''],
  ['https://gdeltmonitor.com/?tab=bogus&foo=1#h', ''],
]) {
  const h = createHarness(href, view);
  h.ctx.restoreBriefingTab();
  h.ctx.syncFeedControls();
  assert.equal(h.els.get('latestTab').getAttribute('aria-selected'), 'true', href);
  assert.equal(h.els.get('briefingPanel').hidden, false, href);
  assert.equal(h.els.get('radarPanel').hidden, true, href);
  assert.equal(new URL(h.locationObj.href).searchParams.has('tab'), false, href);
  assert.equal(new URL(h.locationObj.href).searchParams.get('foo'), '1', href);
  assert.equal(new URL(h.locationObj.href).hash, '#h', href);
  assert.equal(h.historyCalls.length, 1, href);
}

// 5. popstate navigation switches cleanly between `/` and `/?tab=radar`
{
  const h = createHarness('https://gdeltmonitor.com/?tab=radar', '');
  h.ctx.restoreBriefingTab();
  h.ctx.syncFeedControls();
  await new Promise(r => setImmediate(r));
  assert.equal(h.els.get('radarPanel').hidden, false);

  h.locationObj.setHref('https://gdeltmonitor.com/');
  h.ctx.restoreBriefingTab();
  h.ctx.syncFeedControls();
  assert.equal(h.els.get('briefingPanel').hidden, false);
  assert.equal(h.els.get('radarPanel').hidden, true);

  h.locationObj.setHref('https://gdeltmonitor.com/?tab=radar');
  h.ctx.restoreBriefingTab();
  h.ctx.syncFeedControls();
  assert.equal(h.els.get('radarPanel').hidden, false);
  assert.equal(h.els.get('briefingPanel').hidden, true);
  assert.equal(h.radarRequests.length, 1, 'returning to same view via popstate reuses rendered Radar');
}

console.log(JSON.stringify({ radar_deeplink: 'ok' }));
