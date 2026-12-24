import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const src = fs.readFileSync(new URL('../../dashboard/static/js/dashboard.js', import.meta.url), 'utf8');
const controls = src.slice(src.indexOf('function setTopic(view)'), src.indexOf('let activityWindow'));
const disclosure = src.slice(src.indexOf('let sourceDisclosureAutomatic'), src.indexOf("document.getElementById('jumpToArticles')"));
const labels = src.slice(src.indexOf('function hoursLabel'), src.indexOf('function renderArticle'));
const params = src.slice(src.indexOf('function buildArticleParams'), src.indexOf('function _viewLabel'));
const filters = src.slice(src.indexOf('function setMoreFiltersOpen'), src.indexOf('function applyFilter'));
const languages = src.slice(src.indexOf('const _enBtn'), src.indexOf('// Fast, styled hover tooltip'));
const bars = [];
const buttons = [];
const noop = () => {};
let focused;
function focus() { focused = this; }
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
  dateFrom: {}, dateTo: {}, sourceArticles: { open: false }, sourceArticlesSummary: {},
  articleHeading: { focus, scrollIntoView: noop },
  moreFiltersDrawer: { style: {} },
  moreFiltersBtn: { classList: { toggle: noop }, setAttribute(key, value) { this[key] = value; } },
  languageSelect: {},
  enOnlyToggle: { addEventListener: noop, classList: { toggle: noop }, setAttribute: noop },
};
const state = { page: 3, view: '', hours: '24', order: 'importance', en_only: true };
let request;
let updates = 0;
const ctx = vm.createContext({
  state, URLSearchParams, viewsById: { europe: { id: 'europe', name: 'Europe' } },
  getComputedStyle: () => ({ color: 'black' }),
  document: {
    getElementById: id => elements[id], querySelectorAll: () => [],
    createElement: () => ({ setAttribute: noop, focus }),
  },
  setTimeout: noop, setTopicMenu: noop,
  renderMatchProfile: noop, resetDailyRecap: noop,
  updateUrl() { updates++; },
  fetchArticles() { request = ctx.buildArticleParams(state); },
});
vm.runInContext(controls + params + disclosure + labels + filters + languages, ctx);
const choice = { dataset: { topic: 'europe' }, querySelector: () => null, appendChild: noop };
const counts = Array(168).fill(0);
counts[48] = 17;
ctx.drawTopicVolume(choice, '2026-12-01T08:15:00Z', counts);
assert.equal(bars.length, 168);
assert.equal(bars[48][3], 44);
assert.equal(buttons.length, 7);
assert.match(buttons[2].title, /17 articles/);
function checkFocus(key, index) {
  chart.onkeydown({ key, currentTarget: chart, target: focused, preventDefault: noop });
  assert.equal(focused, buttons[index]);
  assert.deepEqual(buttons.filter(b => b.tabIndex === 0), [focused]);
}
assert.deepEqual(buttons.filter(b => b.tabIndex === 0), [buttons[6]]);
buttons[6].focus();
checkFocus('ArrowRight', 0);
checkFocus('ArrowLeft', 6);
checkFocus('Home', 0);
checkFocus('End', 6);
ctx.updateSourceSummary(100);
assert.match(elements.sourceArticlesSummary.textContent, /24h · English only/);
ctx.setMoreFiltersOpen(true);
buttons[2].onclick();
assert.equal(elements.moreFiltersBtn['aria-expanded'], 'false');
assert.equal(elements.moreFiltersDrawer.style.display, 'none');
assert.equal(elements.sourceArticles.open, true);
assert.equal(focused, elements.articleHeading);
ctx.updateSourceSummary(17);
assert.match(elements.sourceArticlesSummary.textContent,
  /17 stories · 2026-12-03 08:15:00 – 2026-12-04 08:14:59 UTC · English only/);
state.order = 'date';
ctx.updateSourceSummary(17);
assert.match(elements.sourceArticlesSummary.textContent, /^17 articles ·/);
state.order = 'importance';
assert.equal(updates, 1);
assert.equal(request.get('view'), 'europe');
assert.equal(request.get('page'), '1');
assert.equal(request.get('date_from'), '2026-12-03T08:15:00Z');
assert.equal(request.get('date_to'), '2026-12-04T08:14:59Z');
assert.equal(request.has('hours'), false);
assert.equal(elements.dateFrom.value, '2026-12-03');
ctx.setMoreFiltersOpen(true);
Object.assign(state, { language: 'es', en_only: false });
buttons[6].onclick();
ctx.updateSourceSummary(1);
assert.match(elements.sourceArticlesSummary.textContent, /^1 article ·/);
assert.equal(elements.moreFiltersBtn['aria-expanded'], 'false');
assert.equal(request.get('language'), 'es');
assert.equal(request.get('en_only'), '0');
assert.equal(request.get('date_to'), '2026-12-08T08:14:59Z');

// Reopen the same region from a shared URL through the shipped restore path.
elements.articleList = { dataset: {} };
ctx.setMoreFiltersOpen(true);
Object.assign(ctx, {
  clearTimeout: noop, debounceTimer: null, window: {}, location: { search: '?' + request },
  FILTER_INPUT_MAP: {}, TIME_LADDER: [24], readMatchTypes: noop,
  syncTopicRss: noop, syncFeedMode: noop,
});
Object.assign(state, { hours: '24', date_from: '', date_to: '', view: '' });
elements.sourceArticles.open = false;
const restore = src.slice(src.indexOf('function restoreFeedUrl'), src.indexOf("window.addEventListener('popstate'"));
vm.runInContext(restore, ctx);
ctx.restoreFeedUrl();
assert.equal(state.date_from, '2026-12-07T08:15:00Z');
assert.equal(state.date_to, '2026-12-08T08:14:59Z');
assert.equal(state.view, 'europe');
assert.equal(state.hours, '');
assert.equal(elements.sourceArticles.open, true);
assert.equal(elements.moreFiltersBtn['aria-expanded'], 'false');
assert.equal(elements.languageSelect.value, 'es');
ctx.updateSourceSummary(1);
assert.match(elements.sourceArticlesSummary.textContent, /^1 article · .* UTC · Spanish$/);
ctx.location.search = '?hours=24';
ctx.restoreFeedUrl();
assert.equal(elements.languageSelect.value, 'en');
assert.equal(state.en_only, true);
ctx.location.search = '?language=en&en_only=0';
ctx.restoreFeedUrl();
assert.equal(ctx.englishSelected(), true);
assert.equal(ctx.buildArticleParams(state).get('language'), 'en');
ctx.location.search = '?language=spa';
ctx.restoreFeedUrl();
assert.equal(ctx.articleLanguageLabel(), 'Spanish');
ctx.location.search = '?' + request;
ctx.restoreFeedUrl();
state.date_to = '';
assert.equal(ctx.articleWindowLabel(), 'From 2026-12-07 08:15:00 UTC');
state.date_from = '';
state.date_to = '2026-12-08';
assert.equal(ctx.articleWindowLabel(), 'Through 2026-12-08 UTC');
