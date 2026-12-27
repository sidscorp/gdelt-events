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
  const index = read('templates/index.html');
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
const views = GROUPS.flatMap((group, g) => Array.from({ length: 9 }, (_, i) => ({
  id: `t${g}-${i}`, name: g === 3 && i === 8 ? 'Zebra trade' : `${group.split(' ')[0]} topic ${i + 1}`,
  group, description: 'Synthetic',
})));
const html = fixture();
const TYPES = { '.css': 'text/css', '.js': 'text/javascript', '.svg': 'image/svg+xml' };

async function route(route) {
  const url = new URL(route.request().url());
  if (url.origin !== ORIGIN) return route.abort();
  if (url.pathname === '/') return route.fulfill({ contentType: 'text/html', body: html });
  if (url.pathname.startsWith('/static/')) {
    const file = path.join(DASH, url.pathname);
    if (!fs.existsSync(file)) return route.abort();
    return route.fulfill({ contentType: TYPES[path.extname(file)] || 'application/octet-stream', body: fs.readFileSync(file) });
  }
  if (url.pathname === '/api/views') return route.fulfill({ json: { views } });
  if (url.pathname === '/api/topic_activity') {
    return route.fulfill({ json: { topics: {}, generated_at: '2026-01-01T00:00:00Z' } });
  }
  return route.abort();
}

const browser = await chromium.launch({ channel: process.env.CHANNEL || undefined });
const errors = [];

async function load(width, height) {
  const context = await browser.newContext({ viewport: { width, height }, serviceWorkers: 'block' });
  await context.route('**/*', route);
  const page = await context.newPage();
  page.on('pageerror', error => errors.push(`${width}x${height}: ${error.message}`));
  await page.goto(`${ORIGIN}/?hours=3`);
  await page.locator('#viewsBar .view-pill').first().waitFor({ state: 'attached' });
  return { context, page };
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
  assert.ok(await hit(page.locator('#topicClose')), `${at} Close stays pinned`);
  assert.ok(await hit(search), `${at} search stays pinned`);
  assert.ok(await sheet.evaluate(el => {
    const r = el.getBoundingClientRect();
    return !!document.elementFromPoint(r.x + r.width / 2, r.y + 3).closest('.topic-tools');
  }), `${at} no rows bleed above the pinned tools`);
  await search.fill('topic');
  assert.equal(await sheet.evaluate(el => el.scrollTop), 0, at);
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
  assert.ok(await page.locator('#topicEmpty').isVisible(), `${at} empty state`);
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
  await page.locator('#viewsBar .topic-star:visible').last().focus();
  await page.keyboard.press('Tab');
  await assertClosed('Tab past the sheet');
  await open();
  await search.focus();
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

try {
  for (const [width, height] of [[820, 502], [820, 512], [820, 513], [960, 400], [390, 844], [568, 320], [320, 480]]) {
    await compact(width, height);
    console.log(`ok ${width}x${height} compact`);
  }
  await desktop(961, 480, 'static');
  console.log('ok 961x480 desktop');
  await desktop(961, 700, 'sticky');
  console.log('ok 961x700 desktop');
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
