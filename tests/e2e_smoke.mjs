// GDELT dashboard front-end smoke test (Playwright).
//
// Verifies the live dashboard renders + its core interactions work, and that
// none of OUR OWN assets/APIs fail. External article thumbnails (other news
// sites, often hotlink-blocked) and the by-design SSE briefing abort are
// ignored — they are not regressions.
//
// Setup (one-time):  npm i playwright && npx playwright install chromium
// Run:               URL=https://gdeltmonitor.com node tests/e2e_smoke.mjs
import { chromium } from 'playwright';
import assert from 'node:assert/strict';

const TARGET = process.env.URL || 'https://gdeltmonitor.com';
const ORIGIN = new URL(TARGET).origin;
const ownFailures = [];

const browser = await chromium.launch({ channel: process.env.CHANNEL || undefined });
const page = await browser.newPage();
page.on('response', (res) => {
  const u = res.url(), s = res.status();
  if (!u.startsWith(ORIGIN)) return;                 // ignore external resources
  if (u.includes('/static/') && s >= 400) ownFailures.push(`${s} ${u}`);
  if (u.includes('/api/') && s >= 500) ownFailures.push(`${s} ${u}`);
});
page.on('pageerror', (e) => ownFailures.push('pageerror: ' + e.message.slice(0, 160)));

const r = { url: TARGET };

async function checkMobileNavigationWithoutScripts() {
  const phone = await browser.newPage({
    javaScriptEnabled: false,
    viewport: { width: 320, height: 754 },
  });
  try {
    await phone.goto(TARGET, { waitUntil: 'load' });
    assert.ok(await phone.locator('#siteMenu').isHidden());
    const nav = phone.getByRole('navigation', { name: 'Site' });
    for (const name of ['Financials', 'About', 'Methodology']) {
      await nav.getByRole('link', { name, exact: true }).click({ trial: true });
    }
  } finally {
    await phone.close();
  }
}

async function checkCoverageLists() {
  const lists = page.locator('#briefingCoverage > details');
  if (!await lists.count()) return 'No coverage data';
  const considered = lists.nth(0);
  const selected = lists.nth(1);
  await selected.locator('summary').first().click();
  await considered.locator('summary').first().press('Enter');
  const first = await considered.locator(':scope > div').boundingBox();
  const second = await selected.locator(':scope > div').boundingBox();
  assert.ok(first && second && first.y + first.height <= second.y, 'Coverage lists must not overlap');
  for (const list of [considered, selected]) {
    const links = list.getByRole('link');
    if (await links.count()) await links.first().click({ trial: true });
  }
  await selected.locator('summary').first().click();
  await considered.locator('summary').first().click();
  return true;
}

async function checkReadingOrder() {
  const latest = page.getByRole('tab', { name: 'Main Stories', exact: true });
  const radar = page.getByRole('tab', { name: 'Under the Radar', exact: true });
  const recap = page.getByRole('tab', { name: 'Daily Recap' });
  assert.equal(await latest.getAttribute('aria-selected'), 'true');
  const title = await page.title();
  await latest.press('ArrowRight');
  if (await radar.isVisible()) {
    assert.ok(await radar.evaluate(tab => document.activeElement === tab));
    assert.equal(await radar.getAttribute('aria-selected'), 'false');
    await radar.press('ArrowRight');
  }
  assert.ok(await recap.evaluate(tab => document.activeElement === tab));
  assert.equal(await recap.getAttribute('aria-selected'), 'false');
  await recap.press('Enter');
  assert.ok(await page.locator('#dailyRecapPanel').isVisible());
  assert.ok(await page.locator('#briefingPanel').isHidden());
  assert.match(await page.title(), /^Daily Recap.* — GDELT Monitor$/);
  await latest.click();
  assert.equal(await page.title(), title);
  await page.getByRole('button', { name: 'Source articles', exact: true }).click();
  assert.ok(await page.locator('#searchInput').isVisible());
  assert.ok(await page.locator('#articleHeading').evaluate(h => document.activeElement === h));
}

async function checkDeepLinks() {
  const topic = 'geopolitics-conflict';
  const pill = page.locator(`.view-pill[data-view-id="${topic}"]`);
  const hours = () => page.locator('.time-pill.active').getAttribute('data-hours');
  const selectedView = () => page.locator('.view-pill.active').getAttribute('data-view-id');
  const param = name => new URL(page.url()).searchParams.get(name);
  const search = page.locator('#searchInput');
  const sort = page.locator('#sortSelect');
  const english = page.locator('#enOnlyToggle');

  await page.goto(ORIGIN + '/?hours=6&q=solar%20power&sort=oldest&en_only=0');
  await pill.waitFor();
  assert.equal(await hours(), '6');
  assert.equal(await search.inputValue(), 'solar power');
  assert.equal(await sort.inputValue(), 'oldest');
  assert.equal(await english.getAttribute('aria-pressed'), 'false');
  assert.equal(await page.locator('#feedMode [data-order="date"]').getAttribute('aria-pressed'), 'true');
  await pill.click();
  assert.equal(param('view'), topic);
  assert.equal(await page.title(), 'Geopolitics & Conflict — GDELT Monitor');
  await page.goBack();
  assert.equal(await page.locator('.view-pill.active').count(), 0);
  assert.equal(await page.title(), 'World news — GDELT Monitor');
  assert.equal(await hours(), '6');
  assert.equal(await search.inputValue(), 'solar power');
  await page.goForward();
  assert.equal(await selectedView(), topic);

  await page.goto(ORIGIN + '/?view=' + topic + '&hours=24');
  await pill.waitFor();
  assert.equal(await selectedView(), topic);
  assert.equal(await hours(), '24');
  await page.click('.time-pill[data-hours="72"]');
  assert.equal(param('hours'), '72');
  await english.click();
  assert.equal(param('en_only'), '0');
  assert.equal(await page.locator('#languageSelect').inputValue(), '');
  assert.ok(await search.isVisible());
  await search.fill('chips & solar');
  await page.waitForURL(url => url.searchParams.get('q') === 'chips & solar');
  await sort.selectOption('oldest');
  assert.equal(param('sort'), 'oldest');
  await page.goBack();
  assert.equal(await sort.inputValue(), 'newest');
  await page.goBack();
  assert.equal(await search.inputValue(), '');
  await page.goBack();
  assert.equal(await english.getAttribute('aria-pressed'), 'true');
  await page.goBack();
  assert.equal(await hours(), '24');

  await page.goto(ORIGIN + '/?sort=oldest');
  await pill.waitFor();
  assert.equal(await sort.inputValue(), 'oldest');
  assert.equal(await sort.evaluate(el => el.hidden), false);
  await page.goto(ORIGIN + '/?view=unknown&hours=6x&sort=wrong&en_only=no&q=%FF');
  await pill.waitFor();
  assert.equal(await page.locator('.view-pill.active').count(), 0);
  assert.equal(await hours(), '24');
  assert.equal(await search.inputValue(), '');
  assert.equal(await sort.evaluate(el => el.hidden), true);
  assert.equal(await english.getAttribute('aria-pressed'), 'true');
}

try {
  await page.goto(TARGET, { waitUntil: 'domcontentloaded', timeout: 30000 });
  await checkReadingOrder();
  r.readingOrder = true;
  await page.waitForSelector('#articleList li.article', { timeout: 30000 });
  r.articles = await page.locator('#articleList li.article').count();
  const groups = page.locator("#articleList > .feed-group");
  assert.ok(await groups.count() > 0);
  assert.equal(await groups.locator("h3.feed-time").count(), await groups.count());
  assert.equal(await groups.locator("li.article").count(), r.articles);
  assert.equal(await groups.locator(".article-time").count(), 0);

  await page.click('#themeBtn');
  await page.check('input[name="readingTheme"][value="night"]');
  r.darkOn = await page.evaluate(() => document.body.classList.contains('dark'));
  await page.check('input[name="readingTheme"][value="paper"]');
  await page.click('#readingClose');
  r.darkOff = await page.evaluate(() => document.body.classList.contains('dark'));

  await page.click('.time-pill[data-hours="24"]');
  await page.waitForTimeout(3000);
  r.articlesAfter = await page.locator('#articleList li.article').count();

  r.briefingVisible = await page.locator('#briefingPanel').isVisible().catch(() => false);
  r.coverageLists = await checkCoverageLists();
  await checkMobileNavigationWithoutScripts();
  r.mobileNavigationWithoutScripts = true;
  await checkDeepLinks();
  r.deepLinks = true;
} catch (e) {
  r.fatal = e.message.slice(0, 160);
}
r.ownFailures = ownFailures;
r.pass = !r.fatal && r.articles > 0 && r.darkOn === true && r.darkOff === false
         && r.articlesAfter > 0 && ownFailures.length === 0;
await browser.close();
console.log(JSON.stringify(r, null, 2));
process.exit(r.pass ? 0 : 1);
