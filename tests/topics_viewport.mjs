// Compact Topics sheet and topic search, on the real templates, CSS and JS.
// Every request is served from this checkout or stubbed; nothing leaves the machine.
//   CHANNEL=chrome node tests/topics_viewport.mjs
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright';

const DASH = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', 'dashboard');
const ORIGIN = 'https://gdeltmonitor.com';
const read = file => fs.readFileSync(path.join(DASH, file), 'utf8').replace(/^\uFEFF/, '');

function fixture() {
  const index = read('templates/index.html')
    .replace("{% include '_reading_dialog.html' %}", () => read('templates/_reading_dialog.html'));
  const block = name => index.match(new RegExp(`{% block ${name} %}([\\s\\S]*?){% endblock %}`))[1];
  return read('templates/base.html')
    .replace(/{% block theme_toggle %}[\s\S]*?{% endblock %}/, '')
    .replace(/{% block (page_css|content|scripts) %}{% endblock %}/g, (_, name) => block(name))
    .replace('{{ radar_views|default([])|tojson }}', '[]')
    .replace(/{{ (zone|name|clock_zone) }}/g, 'UTC')
    .replace(/{#[\s\S]*?#}|{%[\s\S]*?%}|{{[\s\S]*?}}/g, '')
    .replace(' data-ssr="1" data-snap-key=""', '');
}

const GROUPS = ['Technology & AI', 'Security', 'Health & Science', 'World & Economy'];
const NAMED = { 't2-7': ['medical-devices', 'Medical Devices'], 't2-8': ['fda-agency', 'FDA'], 't3-8': ['t3-8', 'Zebra trade'] };
const views = GROUPS.flatMap((group, g) => Array.from({ length: 9 }, (_, i) => {
  const [id, name] = NAMED[`t${g}-${i}`] || [`t${g}-${i}`, `${group.split(' ')[0]} topic ${i + 1}`];
  return { id, name, group, description: 'Synthetic' };
}));
const found = (extra = {}) => ({
  // Old on purpose, so the index always reads as a snapshot.
  start: '2025-12-22T00:00:00Z', end: '2025-12-25T23:45:00Z', entities: [], registry: [], topics: [],
  stories: [], matched: 0, truncated: false, ...extra,
});
const hitStory = (title, url, extra = {}) => ({
  title, url, stamp: '2026-12-24T14:05:00Z', outlet: 'Wire', cluster: null,
  matched_in: 'title', excerpt: '', ...extra,
});
const MEDTRONIC = {
  id: 'sec:1613103', name: 'Medtronic plc', symbol: 'MDT', exchange: 'NYSE', lookup: 'MEDTRONIC',
  via: 'Company name', as_of: '2026-12-20',
};
const SEARCHES = {
  mdt: found({
    companies: [{ ...MEDTRONIC, via: 'Ticker' }, { ...MEDTRONIC, id: 'sec:0', name: 'Unnamed Holdings', lookup: '' }],
    matched: 1,
    stories: [hitStory('Unrelated MDT timetable', 'https://news.test/mdt')],
    related: [{ name: 'Acme Clinic', kind: 'Organization', stories: 2 },
      { name: 'Acme Sprint', kind: 'Unverified name', stories: 2 }],
  }),
  med: found({
    registry: ['Medtronic', 'Medtronic Sofamor Danek'],
    entities: [{ name: 'Medtronic', kind: 'Organization', documents: 2 }],
  }),
  medtronic: found({
    companies: [MEDTRONIC], registry: ['Medtronic'], matched: 500, truncated: true,
    entities: [
      { name: 'Medtronic', kind: 'Organization', documents: 2 },
      { name: 'Medtronic Diabetes', kind: 'Organization', documents: 1 },
    ],
    topics: [{ id: 't0-0', count: 2 }, { id: 'medical-devices', count: 1 }, { id: 'custom-9', count: 9 }],
    stories: [
      hitStory('Medtronic <img src=x> recall', 'https://news.test/a'),
      hitStory('Pump event', '/event/cabc123', { cluster: 'cabc123' }),
      hitStory('Device update', 'https://news.test/b', { matched_in: 'article', excerpt: 'Shares of Medtronic rose' }),
      hitStory('Script link', 'javascript:alert(1)'),
      hitStory('Traversal event', '/event/x', { cluster: '../admin' }),
    ],
  }),
  harvest: found({
    matched: 1, stories: [hitStory('Harvest season opens', 'https://news.test/harvest')],
    companies: ['Foods', 'Energy'].map((word, i) => ({
      ...MEDTRONIC, id: `sec:${40 + i}`, name: `Harvest ${word} Co`, lookup: `HARVEST ${word.toUpperCase()}`,
      symbol: `HV${i}`, via: 'Possible name · starts with',
    })),
    entities: [{ name: 'Jane Harvest', kind: 'Person', documents: 3 }],
  }),
  slow: found({ matched: 1, stories: [hitStory('Slow stale result', 'https://news.test/slow')] }),
};
const story = (title, cluster, section = '') => ({ title, cluster, section });
const PREVIEWS = {
  't0-0': { age_minutes: 125, stories: [
    story('Chip export rules tighten', 'c1', 'NEW'), story('Data centre power deal', 'c2', 'ONGOING'),
    story('<img src=x onerror="window.injected=1"> markup headline', 'c3'), story('Fourth headline', 'c4'),
  ] },
  't1-0': { age_minutes: 20, stories: [story('Export controls reach networks', 'c1'), story('Grid attack traced', 'c2', 'NEW')] },
  't2-0': { age_minutes: 20, stories: [story('Clinics adopt new chips', 'c1', 'ONGOING')] },
  't3-8': { age_minutes: 20, stories: [story('Tariff talks resume', 'c9')] },
};
// trend, recent: three qualify; t2-1 lacks volume and t3-0 falls short of the ratio.
// Then distinct headlines and their trend. t3-1 is one report syndicated widely, t3-2 comes from a
// snapshot without headline counts, t3-3 has too few headlines and t3-4 nothing to compare with.
const SIGNALS = {
  't0-0': [3.2, 40, 30, 2.4], 't1-0': [2.1, 25, 14, 1.8], 't2-0': [1.5, 10, 10, 1.5], 't2-1': [9, 9, 9, 9],
  't3-0': [1.49, 100, 80, 2], 't3-1': [9, 200, 1, 0.5], 't3-2': [9, 200], 't3-3': [9, 200, 9, 4],
  't3-4': [9, 200, 50, null],
};
function activity(mode) {
  const age = mode === 'stale' ? 91 * 60000 : mode === 'frozen' ? 3 * 86400000 : 0;
  return {
    ...(mode === 'frozen' && { frozen_preview: true }),
    generated_at: new Date(Date.now() - age).toISOString(),
    hourly_start: new Date(Date.now() - age - 7 * 86400000).toISOString().replace(/\.\d+Z/, 'Z'),
    topics: Object.fromEntries(views.map(view => {
      const [trend, recent, recent_titles, title_trend] = SIGNALS[view.id] || [0.8, 3, 3, 0.8];
      return [view.id, {
        count: 120, trend, recent, recent_titles, title_trend, hourly: Array.from({ length: 168 }, (_, i) => i % 24),
      }];
    })),
  };
}
const html = fixture();
const TYPES = { '.css': 'text/css', '.js': 'text/javascript', '.svg': 'image/svg+xml' };

async function route(route, stub) {
  const url = new URL(route.request().url());
  if (url.origin !== ORIGIN) return route.abort();
  if (url.pathname === '/') return route.fulfill({ contentType: 'text/html', body: html });
  if (url.pathname.startsWith('/static/')) {
    const file = path.join(DASH, url.pathname);
    if (!fs.existsSync(file)) return route.abort();
    return route.fulfill({ contentType: TYPES[path.extname(file)] || 'application/octet-stream', body: fs.readFileSync(file) });
  }
  if (url.pathname === '/api/views') return route.fulfill({ json: { views } });
  if (url.pathname === '/api/topic_previews') return route.fulfill({ json: { topics: PREVIEWS } });
  if (url.pathname === '/api/discovery') {
    const q = url.searchParams.get('q');
    stub.searches.push(q);
    if (q === 'boom') return route.fulfill({ status: 503, json: { error: 'x' } });
    if (q === 'slow') await new Promise(resolve => setTimeout(resolve, 900));
    // An aborted request can no longer be answered.
    return route.fulfill({ json: SEARCHES[q.toLowerCase()] || found() }).catch(() => {});
  }
  if (url.pathname === '/api/topic_activity') {
    stub.requests.push(url.searchParams);
    if (stub.activity === 'error') return route.fulfill({ status: 503, json: { error: 'x' } });
    return route.fulfill({ json: activity(stub.activity) });
  }
  return route.abort();
}

const browser = await chromium.launch({ channel: process.env.CHANNEL || undefined });
const errors = [];

async function load(width, height, mode = 'ok') {
  const context = await browser.newContext({ viewport: { width, height }, serviceWorkers: 'block' });
  const stub = { activity: mode, requests: [], searches: [] };
  await context.route('**/*', request => route(request, stub));
  const page = await context.newPage();
  page.on('pageerror', error => errors.push(`${width}x${height}: ${error.message}`));
  await page.goto(`${ORIGIN}/?hours=3`);
  await page.locator('#viewsBar .view-pill').first().waitFor({ state: 'attached' });
  if (mode === 'ok' || mode === 'frozen') await page.locator('#viewsBar .view-pill .topic-spark').first().waitFor({ state: 'attached' });
  else await page.locator('#activityError').waitFor({ state: 'attached' });
  await page.waitForFunction(() => document.querySelector('#viewsBar .topic-group-count').textContent);
  await page.waitForLoadState('networkidle');
  return { context, page, stub };
}

const expanded = page => page.locator('#topicMenu').getAttribute('aria-expanded');
const shown = page => page.locator('#viewsBar .view-pill-name')
  .evaluateAll(els => els.filter(el => el.offsetParent !== null || el.getClientRects().length).map(el => el.textContent));
const focusedId = page => page.evaluate(() => document.activeElement.id);
// True when the element's centre is what a tap there would actually reach.
const hit = locator => locator.evaluate(el => {
  const box = el.getBoundingClientRect();
  const top = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
  return !!top && (top === el || el.contains(top));
});

async function compact(width, height) {
  const at = `${width}x${height}`;
  const { context, page } = await load(width, height);
  const sheet = page.locator('#topics');
  const search = page.locator('#topicSearch');
  const open = async () => {
    await page.locator('#topicMenu').click();
    assert.equal(await expanded(page), 'true', at);
  };
  const assertClosed = async why => {
    assert.equal(await expanded(page), 'false', `${at} ${why}`);
    assert.equal(await sheet.isVisible(), false, `${at} ${why}`);
  };

  await assertClosed('initially');
  await open();
  const box = await sheet.boundingBox();
  assert.ok(box.x >= 0 && box.y >= 0 && box.x + box.width <= width && box.y + box.height <= height,
    `${at} sheet inside viewport: ${JSON.stringify(box)}`);
  assert.equal(await sheet.evaluate(el => getComputedStyle(el).position), 'fixed', at);
  assert.equal(await focusedId(page), 'allTopics', `${at} search is not autofocused`);
  assert.ok(await hit(page.locator('#topicClose')), `${at} Close reachable`);

  await sheet.evaluate(el => { el.scrollTop = el.scrollHeight; });
  const last = page.locator('#viewsBar .view-pill').last();
  assert.ok(await hit(last), `${at} last topic reachable after scrolling`);
  const first = page.locator('#viewsBar .view-pill').first();
  assert.ok(await hit(page.locator('#topicClose')), `${at} Close stays pinned`);
  assert.ok(await hit(search), `${at} search stays pinned`);
  assert.ok(await hit(page.locator('#topicLegend')), `${at} chart legend stays pinned`);
  assert.ok(await sheet.evaluate(el => {
    const r = el.getBoundingClientRect();
    return !!document.elementFromPoint(r.x + r.width / 2, r.y + 3).closest('.topic-tools');
  }), `${at} no rows bleed above the pinned tools`);
  await first.evaluate(el => el.scrollIntoView({ block: 'center' }));
  assert.ok(await hit(first), `${at} first topic reachable`);
  await sheet.evaluate(el => { el.scrollTop = el.scrollHeight; });
  await search.fill('topic');
  assert.equal(await sheet.evaluate(el => el.scrollTop), 0, at);
  assert.ok(await page.locator('#topicBreakout').isHidden(), `${at} no breakout during search`);
  await search.fill('');
  await page.locator('#topicClose').click();
  await assertClosed('Close');
  assert.equal(await focusedId(page), 'topicMenu', `${at} Close returns focus`);
  await open();
  assert.equal(await sheet.evaluate(el => el.scrollTop), 0, `${at} reopens at the top`);

  await search.fill('  ZEBRA ');
  assert.deepEqual(await shown(page), ['Zebra trade'], at);
  assert.equal(await page.locator('#viewsBar .topic-row:not([hidden])').count(), 1, at);
  await search.fill('no such topic');
  assert.deepEqual(await shown(page), [], at);
  await page.getByText('No stories or names match “no such topic” in this window.').waitFor();
  assert.ok(await page.locator('#topicEmpty').isHidden(), `${at} no misleading empty state`);
  await search.fill('qq');
  assert.ok(await page.locator('#topicEmpty').isVisible(), `${at} short query empty state`);
  await search.fill('');
  assert.ok(await page.locator('#topicEmpty').isHidden(), at);

  await search.fill('zebra');
  await page.getByRole('button', { name: 'Star Zebra trade' }).click();
  await page.locator('#myTopics').click();
  await search.fill('security');
  assert.deepEqual(await shown(page), [], `${at} starred and searched`);
  assert.ok(await page.locator('#topicEmpty').isVisible(), at);
  await search.fill('zeb');
  assert.deepEqual(await shown(page), ['Zebra trade'], at);
  await page.locator('#viewsBar .view-pill:visible').click();
  await assertClosed('selection');
  assert.equal(new URL(page.url()).searchParams.get('view'), 't3-8', at);
  assert.equal(await search.inputValue(), '', `${at} selection clears search`);

  await open();
  await search.fill('zeb');
  await page.keyboard.press('Escape');
  await assertClosed('Escape');
  assert.equal(await focusedId(page), 'topicMenu', `${at} Escape returns focus`);
  assert.equal(await search.inputValue(), '', `${at} Escape clears search`);

  await open();
  await page.mouse.click(3, height - 3);
  await assertClosed('outside click');

  await open();
  await page.locator('#viewsBar .topic-expand:visible').last().focus();
  await page.keyboard.press('Tab');
  await assertClosed('Tab past the sheet');
  await open();
  await page.locator('#topicClose').focus();
  await page.keyboard.press('Shift+Tab');
  await assertClosed('Shift+Tab before the sheet');

  const back = page.locator('#backToTopics');
  await page.evaluate(() => { document.getElementById('sourceArticles').open = true; });
  if (await back.isVisible()) {
    await back.click();
    assert.equal(await expanded(page), 'true', `${at} Topics link opens the sheet`);
    await page.locator('#topicClose').click();
  }

  await open();
  await search.fill('zeb');
  await page.setViewportSize({ width: 1100, height: 800 });
  await page.waitForFunction(() => document.getElementById('topicMenu').getAttribute('aria-expanded') === 'false');
  assert.ok(await sheet.isVisible(), `${at} desktop sidebar`);
  await page.setViewportSize({ width, height });
  await assertClosed('back from desktop');
  await context.close();
}

async function desktop(width, height, position) {
  const at = `${width}x${height}`;
  const { context, page } = await load(width, height);
  const search = page.locator('#topicSearch');
  assert.equal(await page.locator('#topics').evaluate(el => getComputedStyle(el).position), position, at);
  assert.ok(await page.locator('#topicClose').isHidden(), at);
  const scroller = page.locator('#topicScroll');
  assert.ok(await scroller.evaluate(el => el.scrollHeight > el.clientHeight && el.clientHeight > 100), `${at} scroll area`);
  for (const pill of [page.locator('#viewsBar .view-pill').last(), page.locator('#viewsBar .view-pill').first()]) {
    await pill.evaluate(el => el.scrollIntoView({ block: 'center' }));
    assert.ok(await hit(pill), `${at} first and last reachable`);
  }
  await scroller.evaluate(el => { el.scrollTop = el.scrollHeight; });
  assert.ok(await page.locator('#topicLegend').isVisible(), `${at} chart legend`);
  await search.fill('zebra');
  await page.locator('#viewsBar .view-pill:visible').click();
  assert.equal(await search.inputValue(), 'zebra', `${at} selection keeps search`);
  assert.deepEqual(await shown(page), ['Zebra trade'], at);
  await search.focus();
  await page.keyboard.press('Escape');
  assert.equal(await search.inputValue(), '', `${at} native Escape clears search`);
  const sidebarWidth = () => page.locator('.dashboard-layout')
    .evaluate(el => el.style.getPropertyValue('--topics-width'));
  await page.locator('#topicsResizer').focus();
  await page.keyboard.press('ArrowLeft');
  assert.equal(await sidebarWidth(), '384px', at);
  await page.locator('#topicsCollapse').click();
  assert.ok(await page.locator('#topics').isHidden(), at);
  await page.reload();
  assert.ok(await page.locator('#topics').isHidden(), `${at} collapse persists`);
  await page.locator('#topicsReveal').click();
  assert.ok(await page.locator('#topics').isVisible(), at);
  assert.equal(await sidebarWidth(), '384px', `${at} width persists`);
  await context.close();
}

async function explorer(width, height) {
  const at = `${width}x${height}`;
  const narrow = width <= 960;
  const { context, page, stub } = await load(width, height);
  const search = page.locator('#topicSearch');
  const openTopics = async () => { if (narrow && await expanded(page) !== 'true') await page.locator('#topicMenu').click(); };
  const breakout = page.locator('.breakout-item');
  await openTopics();
  assert.equal(stub.requests.at(-1).get('hourly'), '1', at);
  assert.deepEqual(await page.locator('.breakout-name').allTextContents(), ['Technology topic 1', 'Security topic 1'], at);
  assert.equal(await breakout.first().locator('.breakout-ratio').textContent(), '↑3.2×', at);
  assert.equal(await page.locator('.breakout-headline').count(), 0, `${at} no cached headline as the cause`);
  assert.equal(await breakout.first().locator('.breakout-meta').textContent(), '40 tagged articles · 30 distinct headlines', at);
  assert.equal(await breakout.first().locator('.breakout-ratio').getAttribute('title'),
    'Raw article volume, not a count of events', at);
  assert.equal(await page.locator('#viewsBar .view-pill .topic-spark').count(), 36, at);
  const line = await page.locator('#viewsBar .spark-line').first().getAttribute('d');
  assert.equal(line.split(' L').length, 24, `${at} 24 hourly points`);
  assert.equal(await page.locator('#viewsBar .topic-spark title').first().textContent(),
    'Articles per hour over 24h, oldest to newest. Peak: 23/h. Each chart has its own scale.', at);
  assert.equal((await page.locator('#topicLegend').textContent()).trim(), 'Articles per hour · last 24h', at);
  await search.fill('Acme Corporation');
  await page.getByText('No stories or names match “Acme Corporation” in this window.').waitFor();
  assert.ok(await page.locator('#topicEmpty').isHidden(), at);
  await search.fill('');
  assert.match(await page.locator('#activityTime').textContent(), /as of \d/, at);

  await page.locator('#trendingTopics').click();
  assert.deepEqual(await shown(page), ['Technology topic 1', 'Security topic 1', 'Health topic 1'], `${at} trending`);
  assert.equal(await page.locator('#viewsBar .view-pill').count(), 36, `${at} rows are moved, not copied`);
  assert.ok(await page.locator('#topicBreakout').isHidden(), at);
  await page.locator('#allTopics').click();
  assert.deepEqual(await page.locator('#viewsBar .view-pill-name').allTextContents(), views.map(v => v.name), `${at} order restored`);

  await search.fill('power deal');
  assert.deepEqual(await shown(page), ['Technology topic 1'], `${at} headline search`);
  assert.equal(await page.locator('.topic-match:visible').textContent(), 'Data centre power deal', at);
  await search.fill('');

  const expand = page.getByRole('button', { name: 'Preview Technology topic 1', exact: true });
  await expand.click();
  assert.equal(await expand.getAttribute('aria-expanded'), 'true', at);
  const preview = page.locator('#preview-t0-0');
  assert.equal(await preview.locator('li').count(), 3, at);
  assert.deepEqual(await preview.locator('.preview-status').allTextContents(), ['New', 'Developing'], at);
  assert.equal(await preview.locator('.preview-age').textContent(), 'Now briefing 2h old', at);
  assert.deepEqual(await preview.locator('.preview-related button').allTextContents(),
    ['Security topic 1', 'Health topic 1'], `${at} related by shared stories`);
  assert.match(await preview.locator('li').last().textContent(), /<img src=x/, `${at} headlines are text`);
  assert.equal(await page.locator('#topics img').count(), 0, at);
  await page.getByRole('button', { name: 'Preview Technology topic 2', exact: true }).click();
  assert.equal(await page.locator('#preview-t0-1').textContent(), 'Synthetic', `${at} description fallback`);

  const group = page.getByRole('button', { name: /Technology & AI/ });
  assert.equal(await group.locator('.topic-group-count').textContent(), '9', at);
  await group.click();
  assert.equal(await group.getAttribute('aria-expanded'), 'false', at);
  assert.equal((await shown(page)).length, 27, `${at} collapsed group`);
  await search.fill('technology topic 3');
  assert.deepEqual(await shown(page), ['Technology topic 3'], `${at} search reveals`);
  await search.fill('');
  assert.equal((await shown(page)).length, 27, at);
  await group.click();

  await page.locator('#myTopics').click();
  assert.equal(await page.locator('#topicEmpty').textContent(), 'Star a topic to follow it.', at);
  assert.ok(await page.locator('#topicBreakout').isHidden(), at);
  await page.locator('#allTopics').click();
  await page.getByRole('button', { name: 'Star Security topic 2' }).click();
  await page.locator('#myTopics').click();
  assert.deepEqual(await shown(page), ['Security topic 2'], `${at} following`);
  await page.locator('#allTopics').click();

  await page.locator('#chartToggle').click();
  await page.locator('#viewsBar .topic-sparkline').first().waitFor();
  assert.equal(await page.locator('#viewsBar .topic-sparkline').first().locator('button').count(), 7, at);
  await page.locator('#chartToggle').click();

  await breakout.nth(1).click();
  assert.equal(new URL(page.url()).searchParams.get('view'), 't1-0', `${at} breakout selects`);
  await openTopics();
  await expand.evaluate(el => { if (el.getAttribute('aria-expanded') !== 'true') el.click(); });
  await preview.getByRole('button', { name: 'Health topic 1' }).click();
  assert.equal(new URL(page.url()).searchParams.get('view'), 't2-0', `${at} related selects`);

  for (const chord of ['Control+k', 'Meta+k']) {
    if (narrow) { await openTopics(); await page.locator('#topicClose').click(); }
    else await page.locator('#topicsCollapse').click();
    await page.keyboard.press(chord);
    assert.equal(await focusedId(page), 'topicSearch', `${at} ${chord}`);
    assert.ok(await page.locator('#topics').isVisible(), `${at} ${chord}`);
  }
  if (narrow) await page.locator('#topicClose').click();
  await page.evaluate(() => { document.getElementById('sourceArticles').open = true; });
  await page.locator('#searchInput').focus();
  await page.keyboard.press('Control+k');
  assert.equal(await focusedId(page), 'searchInput', `${at} editable targets keep the chord`);
  await context.close();
}

async function frozen(width, height) {
  const at = `${width}x${height} frozen`;
  const { context, page } = await load(width, height, 'frozen');
  if (width <= 960) await page.locator('#topicMenu').click();
  assert.match(await page.locator('#activityTime').textContent(), /^ · Preview snapshot · .*\d{4}.*\d:\d\d/, at);
  assert.ok(await page.locator('#activityError').isHidden(), at);
  assert.ok(await page.locator('#topicLegend').isVisible(), at);
  assert.deepEqual(await page.locator('.breakout-name').allTextContents(), ['Technology topic 1', 'Security topic 1'], at);
  await page.locator('#trendingTopics').click();
  assert.deepEqual(await shown(page), ['Technology topic 1', 'Security topic 1', 'Health topic 1'], at);
  await context.close();
}

async function degraded(width, height) {
  const at = `${width}x${height}`;
  for (const mode of ['stale', 'error']) {
    const { context, page, stub } = await load(width, height, mode);
    if (width <= 960) await page.locator('#topicMenu').click();
    assert.match(await page.locator('#activityErrorText').textContent(),
      mode === 'stale' ? /stale/ : /unavailable/, `${at} ${mode}`);
    assert.equal(await page.locator('#viewsBar .topic-spark').count(), 0, `${at} ${mode}`);
    assert.ok(await page.locator('#topicLegend').isHidden(), `${at} ${mode} legend`);
    assert.equal((await page.locator('#viewsBar .topic-signal').allTextContents()).join(''), '', `${at} ${mode}`);
    assert.ok(await page.locator('#topicBreakout').isHidden(), at);
    assert.equal((await shown(page)).length, 36, `${at} still browsable`);
    await page.getByRole('button', { name: 'Preview Technology topic 1', exact: true }).click();
    assert.equal(await page.locator('#preview-t0-0 li').count(), 3, `${at} previews survive`);
    await page.locator('#trendingTopics').click();
    assert.match(await page.locator('#topicEmpty').textContent(), /Trending/, at);
    await page.locator('#allTopics').click();
    stub.activity = 'ok';
    await page.locator('#activityRetry').click();
    await breakoutReady(page);
    assert.ok(await page.locator('#activityError').isHidden(), `${at} ${mode} retry`);
    assert.ok(await page.locator('#topicLegend').isVisible(), `${at} ${mode} retry`);
    await context.close();
  }
}
async function discovery(width, height) {
  const at = `${width}x${height} discovery`;
  const narrow = width <= 960;
  const { context, page, stub } = await load(width, height);
  const search = page.locator('#topicSearch');
  const section = page.locator('#discovery');
  const status = page.locator('#discoveryStatus');
  const block = title => page.locator('.discovery-block', { has: page.getByRole('heading', { name: title, exact: true }) });
  const openTopics = async () => { if (narrow && await expanded(page) !== 'true') await page.locator('#topicMenu').click(); };
  const stories = page.locator('#discovery li a');
  const settle = () => page.waitForTimeout(450);
  await openTopics();
  assert.ok(await section.isHidden(), at);
  await search.fill('me');
  await settle();
  assert.match(await status.textContent(), /at least 3 characters/, at);
  assert.deepEqual(stub.searches, [], `${at} no short queries`);

  for (const q of ['med', 'medt', 'med']) await search.fill(q);
  await block('Companies, people & places').waitFor();
  assert.deepEqual(stub.searches, ['med'], `${at} debounced`);
  assert.equal(await block('Related topics').count(), 0, `${at} prefix makes no topic claim`);
  assert.equal(await block('FDA device registry · not article counts').getByRole('button', { name: 'Medical Devices', exact: true }).count(), 0, at);
  assert.match(await status.textContent(), /Names are listed below/, at);
  await block('FDA device registry · not article counts').getByRole('button', { name: 'Medtronic Sofamor Danek' }).click();
  assert.equal(await search.inputValue(), 'Medtronic Sofamor Danek', `${at} registry suggestion`);
  assert.ok(await page.locator('#topics').isVisible(), `${at} stays open`);
  await settle();
  assert.equal(stub.searches.at(-1), 'Medtronic Sofamor Danek', at);
  await search.fill('med');
  await block('Companies, people & places').getByRole('button', { name: /^Medtronic/ }).click();
  assert.equal(await search.inputValue(), 'Medtronic', `${at} entity click`);
  assert.ok(await page.locator('#topics').isVisible(), at);

  await search.fill('medtronic');
  await block('Recent coverage').waitFor();
  assert.equal(await status.textContent(), 'Newest 500 matching articles; topic counts are within those.', at);
  assert.equal(await page.locator('.discovery-scope').textContent(), 'Dec 22–25 · All languages · titles & summaries', at);
  assert.ok(await page.locator('#topicEmpty').isHidden(), at);
  assert.deepEqual(await stories.allTextContents(),
    ['Medtronic <img src=x> recall', 'Pump event', 'Device update'], `${at} unsafe links dropped`);
  assert.deepEqual(await stories.evaluateAll(links => links.map(a => [a.getAttribute('href'), a.target, a.rel])), [
    ['https://news.test/a', '_blank', 'noopener noreferrer'],
    ['/event/cabc123', '', ''],
    ['https://news.test/b', '_blank', 'noopener noreferrer'],
  ], at);
  assert.equal(await page.locator('#topics img').count(), 0, at);
  assert.equal(await page.locator('.discovery-meta').nth(1).textContent(), 'Dec 24, 14:05 UTC · Wire · Event', at);
  assert.match(await page.locator('.discovery-meta').nth(2).textContent(), /Article · Title or summary match$/, at);
  assert.equal(await page.locator('.discovery-excerpt').textContent(), 'Shares of Medtronic rose', at);
  assert.deepEqual(await block('Related topics').locator('button span').allTextContents(),
    ['Technology topic 1', 'Medical Devices'], `${at} public topics only`);
  const names = block('Companies, people & places');
  assert.deepEqual(await names.locator('span.discovery-chip > span').allTextContents(), ['Medtronic'], `${at} exact name is static`);
  assert.deepEqual(await names.locator('button.discovery-chip > span').allTextContents(), ['Medtronic Diabetes'], at);
  const registry = block('FDA device registry · not article counts');
  assert.deepEqual(await registry.locator('button').allTextContents(), ['Medical Devices', 'FDA'], at);
  const overflow = await page.locator('#topics').evaluate(el => el.scrollWidth - el.clientWidth);
  assert.ok(overflow <= 0, `${at} no sideways scroll: ${overflow}`);
  await stories.last().evaluate(el => el.scrollIntoView({ block: 'center' }));
  assert.ok(await hit(stories.last()), `${at} coverage reachable`);

  assert.equal(await block('Company matches').locator('button').count(), 0, `${at} already the lookup`);
  assert.equal(await page.locator('.discovery-stale').textContent(), 'Index through Dec 25, 2025, 23:45 UTC · snapshot', at);

  await search.fill('MDT');
  const company = block('Company matches');
  await company.waitFor();
  assert.equal(await company.locator('.discovery-note').textContent(),
    'Registry suggestions only. Article counts still match “MDT”.', at);
  assert.equal(await company.locator('button').count(), 1, `${at} no search without a usable name`);
  assert.equal(await company.locator('span.discovery-chip').first().textContent(),
    'Medtronic plcMDT · NYSE · Ticker · Registry 2026-12-20', at);
  assert.deepEqual(await stories.allTextContents(), ['Unrelated MDT timetable'], `${at} literal search kept`);
  const mentioned = block('Also mentioned');
  assert.deepEqual(await mentioned.locator('button').allTextContents(),
    ['Acme ClinicOrganization · 2 matching reports', 'Acme SprintUnverified name · 2 matching reports'], at);
  assert.equal(await mentioned.locator('.discovery-note').last().textContent(),
    'GDELT tagged this as a person, but the name overlaps a company or organization.', at);
  assert.equal(await block('Companies, people & places').count(), 0, at);
  assert.ok(await page.locator('#topics').evaluate(el => el.scrollWidth <= el.clientWidth), `${at} company width`);
  await company.getByRole('button', { name: 'Search “Medtronic”', exact: true }).click();
  assert.equal(await search.inputValue(), 'Medtronic', `${at} explicit company search`);
  assert.ok(await page.locator('#topics').isVisible(), at);
  await page.getByRole('link', { name: 'Pump event' }).waitFor();
  assert.equal(await page.getByText('Unrelated MDT timetable').count(), 0, `${at} old results replaced`);
  assert.equal(stub.searches.at(-1), 'Medtronic', at);
  await search.fill('Harvest');
  const possible = block('Possible companies');
  await possible.waitFor();
  assert.equal(await block('Company matches').count(), 0, `${at} a prefix is not a match`);
  assert.equal(await possible.locator('.discovery-note').textContent(),
    'These registry names start with “Harvest”. They may be unrelated.', at);
  assert.equal(await search.inputValue(), 'Harvest', `${at} nothing selected for the reader`);
  assert.match(await block('Companies, people & places').locator('button').textContent(),
    /Person \(automated label\) · 3 documents$/, at);
  assert.ok(await page.locator('#topics').evaluate(el => el.scrollWidth <= el.clientWidth), `${at} possible width`);
  await possible.getByRole('button', { name: 'Search “Harvest Foods”', exact: true }).click();
  assert.equal(await search.inputValue(), 'Harvest Foods', `${at} explicit possible search`);
  await search.fill('medtronic');
  await block('Recent coverage').waitFor();

  // Re-rendering the topic list must not repeat the search.
  const sent = stub.searches.length;
  await page.evaluate(async () => { await refreshTopicActivity(true); showTopics(topicTab); });
  await settle();
  assert.equal(stub.searches.length, sent, `${at} no requery`);

  await search.fill('slow');
  await page.waitForTimeout(400);
  await search.fill('medtronic');
  await page.waitForTimeout(1200);
  assert.equal(await page.getByText('Slow stale result').count(), 0, `${at} stale reply ignored`);
  assert.equal(await stories.count(), 3, at);

  const before = stub.searches.length;
  await page.locator('#myTopics').click();
  assert.match(await status.textContent(), /Showing Following only/, at);
  assert.equal(await stories.count(), 0, at);
  await page.locator('#trendingTopics').click();
  assert.match(await status.textContent(), /Showing Trending only/, at);
  await settle();
  assert.equal(stub.searches.length, before, at);
  await page.locator('#allTopics').click();
  await block('Recent coverage').waitFor();
  assert.equal(stub.searches.length, before + 1, at);

  await search.fill('boom');
  await page.getByText('Story and name search is unavailable. Topic filtering still works.').waitFor();
  assert.equal(await stories.count(), 0, at);
  await search.fill('technology topic 3');
  assert.deepEqual(await shown(page), ['Technology topic 3'], `${at} local matches are instant`);
  await search.fill('');
  assert.ok(await section.isHidden(), `${at} cleared`);

  const pick = async (title, name, view) => {
    await openTopics();
    await search.fill('medtronic');
    await block(title).getByRole('button', { name }).click();
    assert.equal(new URL(page.url()).searchParams.get('view'), view, `${at} ${title}`);
  };
  await pick('Related topics', /^Technology topic 1/, 't0-0');
  await pick('FDA device registry · not article counts', 'FDA', 'fda-agency');

  if (narrow) {
    await openTopics();
    await search.fill('medtronic');
    await page.locator('#topicClose').click();
    await openTopics();
    assert.equal(await search.inputValue(), '', at);
    assert.ok(await section.isHidden(), `${at} reset on close`);
  }
  await context.close();
}

async function briefingTabs(width, height) {
  const at = `${width}x${height} briefing tabs`;
  const { context, page } = await load(width, height);
  // The fullest row a reader can get: three tabs, a radar count and a recap date.
  await page.evaluate(() => {
    document.getElementById('radarTab').hidden = false;
    _setRadarIndicators(3);
    _setDailyTabDate('2026-12-25');
  });
  const articles = await page.locator('#jumpToArticles').boundingBox();
  for (const id of ['latestTab', 'radarTab', 'dailyRecapTab']) {
    const tab = page.locator(`#${id}`);
    assert.ok(await tab.isVisible() && await hit(tab), `${at} ${id} reachable`);
    const box = await tab.boundingBox();
    assert.ok(box.x >= 0 && box.x + box.width <= width, `${at} ${id} on screen`);
    assert.ok(box.x + box.width <= articles.x || articles.x + articles.width <= box.x ||
      box.y + box.height <= articles.y || articles.y + articles.height <= box.y, `${at} ${id} clear of Articles`);
  }
  assert.ok(await hit(page.locator('#jumpToArticles')), `${at} Articles reachable`);
  assert.equal(await page.locator('#dailyRecapTabDate').isVisible(), width > 368, `${at} date`);
  assert.equal(await page.getByRole('tab', { name: 'Daily Recap', exact: true }).count(), 1, at);
  assert.equal(await page.getByRole('tab', { name: 'Under the Radar', exact: true }).count(), 1, at);
  await page.locator('#dailyRecapTab').click();
  assert.ok(await page.locator('#dailyRecapPanel').isVisible(), `${at} recap opens`);
  await context.close();
}

const breakoutReady = page => page.locator('.breakout-item').first().waitFor();

async function reading(width, height) {
  const at = `${width}x${height}`;
  const { context, page } = await load(width, height);
  const dialog = page.locator('#readingDialog');
  const open = async () => {
    if (width <= 960 && await page.locator('#siteMenu').getAttribute('aria-expanded') !== 'true') {
      await page.locator('#siteMenu').click();
    }
    await page.locator('#themeBtn').click();
    assert.ok(await dialog.isVisible(), at);
  };
  const look = () => page.evaluate(() => ({
    classes: document.body.className,
    dark: localStorage.getItem('gdelt-dark'),
    family: getComputedStyle(document.getElementById('briefingText')).fontFamily,
    size: parseFloat(getComputedStyle(document.querySelector('.reading-sample')).fontSize),
    control: getComputedStyle(document.getElementById('topicSearch')).fontSize,
  }));
  assert.equal(await page.locator('#themeBtn').textContent(), 'Aa', at);
  await open();
  const box = await dialog.boundingBox();
  assert.ok(box.x >= 0 && box.y >= 0 && box.x + box.width <= width && box.y + box.height <= height,
    `${at} dialog inside viewport: ${JSON.stringify(box)}`);
  const before = await look();
  assert.match(before.family, /Georgia/, at);
  await dialog.getByLabel('Sepia').check();
  await dialog.getByLabel('Sans').check();
  await dialog.getByLabel('Large').check();
  let now = await look();
  assert.match(now.classes, /sepia/, at);
  assert.match(now.family, /Avenir Next/, at);
  assert.ok(Math.abs(now.size - before.size * 1.14) < 0.1, `${at} ${now.size}`);
  assert.equal(now.control, before.control, `${at} controls keep their size`);
  await page.keyboard.press('Control+k');
  assert.ok(await dialog.isVisible() && await focusedId(page) !== 'topicSearch', `${at} chord ignored in dialog`);
  await page.keyboard.press('Escape');
  assert.ok(await dialog.isHidden(), at);
  assert.equal(await focusedId(page), 'themeBtn', at);
  await page.reload();
  now = await look();
  assert.match(now.classes, /sepia.*reading-sans.*reading-large/, `${at} persisted`);
  await open();
  assert.ok(await dialog.getByLabel('Sepia').isChecked(), at);
  await dialog.getByLabel('Night').check();
  now = await look();
  assert.equal(now.dark, '1', at);
  assert.match(now.classes, /dark/, at);
  assert.doesNotMatch(now.classes, /sepia/, at);
  await dialog.locator('#readingReset').click();
  now = await look();
  assert.equal(now.dark, '0', at);
  assert.doesNotMatch(now.classes, /dark|sepia|reading-/, at);
  assert.equal(now.size, before.size, at);
  await dialog.locator('#readingClose').click();
  // A dark choice made on another page wins over the stored dashboard theme.
  await page.evaluate(() => localStorage.setItem('gdelt-dark', '1'));
  await page.reload();
  await open();
  assert.ok(await dialog.getByLabel('Night').isChecked(), at);
  await context.close();
}

try {
  await briefingTabs(320, 568);
  await briefingTabs(390, 844);
  console.log('ok 320 and 390 briefing tabs');
  for (const [width, height] of [[820, 502], [820, 512], [820, 513], [960, 400], [390, 844], [568, 320], [320, 480]]) {
    await compact(width, height);
    console.log(`ok ${width}x${height} compact`);
  }
  await desktop(961, 480, 'static');
  console.log('ok 961x480 desktop');
  await desktop(961, 700, 'sticky');
  console.log('ok 961x700 desktop');
  for (const [width, height] of [[1280, 800], [961, 480], [820, 502], [390, 844], [320, 480]]) {
    await explorer(width, height);
    await frozen(width, height);
    await degraded(width, height);
    await reading(width, height);
    await discovery(width, height);
    console.log(`ok ${width}x${height} explorer, frozen snapshot, fallbacks, reading settings, discovery`);
  }
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
