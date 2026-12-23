import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const src = fs.readFileSync(new URL('../../dashboard/static/js/dashboard.js', import.meta.url), 'utf8');
const controls = src.slice(src.indexOf('function regionLabel'), src.indexOf('let activityWindow'));
const params = src.slice(src.indexOf('function buildArticleParams'), src.indexOf('function _viewLabel'));
const bars = [];
const buttons = [];
const noop = () => {};
const canvas = { width: 336, height: 48, getContext: () => ({
  clearRect: noop, fillRect: (...args) => bars.push(args),
}) };
const chart = {
  dataset: {}, setAttribute: noop,
  querySelector: () => canvas, querySelectorAll: () => buttons,
  appendChild(button) { buttons.push(button); button.parentNode = this; },
};
const elements = {
  topicSparkline: { content: { firstElementChild: { cloneNode: () => chart } } },
  dateFrom: {}, dateTo: {}, timePills: { scrollIntoView: noop },
};
const state = { page: 3, view: '', hours: '24', order: 'importance' };
let request;
let updates = 0;
const ctx = vm.createContext({
  state, URLSearchParams, viewsById: { europe: { name: 'Europe' } },
  getComputedStyle: () => ({ color: 'black' }),
  document: {
    getElementById: id => elements[id], querySelectorAll: () => [],
    createElement: () => ({ setAttribute: noop }),
  },
  updateMoreFiltersDot: noop, renderMatchProfile: noop, resetDailyRecapDrawer: noop,
  updateUrl() { updates++; },
  fetchArticles() { request = ctx.buildArticleParams(state); },
});
vm.runInContext(controls + params, ctx);
const choice = { dataset: { topic: 'europe' }, querySelector: () => null, appendChild: noop };
const counts = Array(168).fill(0);
counts[48] = 17;
ctx.drawTopicVolume(choice, '2026-12-01T08:15:00Z', counts);
assert.equal(bars.length, 168);
assert.equal(bars[48][3], 44);
assert.equal(buttons.length, 7);
assert.match(buttons[2].title, /17 articles/);
buttons[2].onclick();
assert.equal(updates, 1);
assert.equal(request.get('view'), 'europe');
assert.equal(request.get('page'), '1');
assert.equal(request.get('date_from'), '2026-12-03T08:15:00Z');
assert.equal(request.get('date_to'), '2026-12-04T08:14:59Z');
assert.equal(request.has('hours'), false);
assert.equal(elements.dateFrom.value, '2026-12-03');
buttons[6].onclick();
assert.equal(request.get('date_to'), '2026-12-08T08:14:59Z');

// Reopen the same region from a shared URL through the shipped restore path.
elements.articleList = { dataset: {} };
elements.languageSelect = {};
Object.assign(ctx, {
  clearTimeout: noop, debounceTimer: null, window: {}, location: { search: '?' + request },
  FILTER_INPUT_MAP: {}, TIME_LADDER: [24], readMatchTypes: noop,
  syncTopicRss: noop, syncEnBtn: noop, syncFeedMode: noop,
});
Object.assign(state, { hours: '24', date_from: '', date_to: '', view: '' });
const restore = src.slice(src.indexOf('function restoreFeedUrl'), src.indexOf("window.addEventListener('popstate'"));
vm.runInContext(restore, ctx);
ctx.restoreFeedUrl();
assert.equal(state.date_from, '2026-12-07T08:15:00Z');
assert.equal(state.date_to, '2026-12-08T08:14:59Z');
assert.equal(state.view, 'europe');
assert.equal(state.hours, '');
