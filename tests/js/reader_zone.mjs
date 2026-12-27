// The shipped dashboard.js and markdown.js: selected time zone and the FDA notices section.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

function node(tag = 'div') {
  return {
    tag, children: [], attributes: {}, style: {}, dataset: {}, hidden: false, value: '', innerHTML: '',
    _text: '', listeners: {},
    get textContent() { return this._text + this.children.map(c => c.textContent).join(' '); },
    set textContent(v) { this._text = String(v); this.children = []; },
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    addEventListener(type, fn) { this.listeners[type] = fn; },
    setAttribute(k, v) { this.attributes[k] = v; },
    getAttribute(k) { return this.attributes[k]; },
    appendChild(c) { this.children.push(c); return c; },
    querySelector: () => null, querySelectorAll: () => [], showModal() {},
  };
}

function load(storage = {}, cookie = '') {
  const elements = new Map();
  const get = id => {
    if (id === 'sourceArticles') return null;
    if (!elements.has(id)) elements.set(id, node());
    return elements.get(id);
  };
  get('clockTz').value = 'America/New_York';
  const ctx = vm.createContext({
    document: { cookie, getElementById: get, createElement: node, body: node(),
      addEventListener() {}, querySelector: () => null, querySelectorAll: () => [] },
    location: { search: '' },
    localStorage: { getItem: k => storage[k] ?? null, setItem: (k, v) => { storage[k] = v; } },
    URLSearchParams, AbortController, performance, console,
    addEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {} }),
    setTimeout() {}, clearTimeout() {}, setInterval() {}, clearInterval() {},
    fetch: () => new Promise(() => {}),
  });
  ctx.window = ctx;
  for (const script of ['dashboard.js', 'markdown.js']) {
    const file = new URL(`../../dashboard/static/js/${script}`, import.meta.url);
    vm.runInContext(fs.readFileSync(file, 'utf8'), ctx, { filename: script });
  }
  const run = code => vm.runInContext(code, ctx);
  return { ctx, get, run, storage };
}

const year = new Date().getUTCFullYear();
const source = (stamp, extra) => ({ carried: true, latest_seen: stamp, link: 'https://a.test/x', ...extra });
const line = written => `<li><strong>Head</strong> — [ONGOING] ${written} UTC · Words [1]</li>`;

// Server default and explicit choices, storage before cookie.
assert.equal(load().run('state.feedZone'), 'America/New_York');
assert.equal(load({}, 'a=1; dashClockTz=Asia/Kolkata').run('state.feedZone'), 'Asia/Kolkata');
assert.equal(load({ dashClockTz: 'UTC' }, 'dashClockTz=Asia/Kolkata').run('state.feedZone'), 'UTC');

const page = load();
const shown = (zone, stamp, written, extra) => {
  page.run(`state.feedZone = '${zone}'`);
  return page.ctx.linkifyCitations(line(written), [source(stamp, extra)]);
};
assert.match(shown('America/New_York', `${year}0701023000`, 'Jul 1, 02:30'), />Jun 30, 22:30 EDT<\/time>/);
assert.match(shown('America/New_York', `${year}0115023000`, 'Jan 15, 02:30'), />Jan 14, 21:30 EST<\/time>/);
assert.match(shown('Asia/Kolkata', `${year}1226224600`, 'Dec 26, 22:46'), />Dec 27, 04:16 GMT\+5:30<\/time>/);
assert.match(shown('UTC', `${year}1226224600`, 'Dec 26, 22:46'), />Dec 26, 22:46 UTC<\/time>/);
// The year appears once it is no longer the current one there.
assert.match(shown('America/New_York', `${year}0101023000`, 'Jan 1, 02:30'),
  new RegExp(`Dec 31, ${year - 1}, 21:30 EST`));
// Only the server's own date for the cited source is rewritten.
assert.ok(!shown('UTC', `${year}1226224600`, 'Dec 25, 10:00').includes('<time'));
assert.ok(!shown('UTC', `${year}1226224600`, 'Dec 26, 22:46', { carried: false }).includes('<time'));
assert.match(shown('America/New_York', `${year}0701023000`, 'Jul 1, 02:30'),
  /data-tip="Still in focus\. Last coverage Jun 30, 22:30 EDT\."[^>]*data-tip-seen=/);

// The badge says where it goes.
assert.match(shown('UTC', `${year}0701023000`, 'Jul 1, 02:30'), /aria-label="ONGOING · Source — [^>]*>ONGOING · Source<\/a>/);
assert.match(shown('UTC', `${year}0701023000`, 'Jul 1, 02:30', { event_url: '/event/abc' }),
  /href="\/event\/abc"[^>]*>ONGOING · Event<\/a>/);

// Either select changes both, persists and resets the header's UTC peek.
const chooser = load({ dashHeaderClockUtc: '1' });
chooser.get('readingZone').value = 'Asia/Tokyo';
chooser.get('readingZone').listeners.change();
assert.equal(chooser.run('state.feedZone'), 'Asia/Tokyo');
assert.equal(chooser.get('clockTz').value, 'Asia/Tokyo');
assert.equal(chooser.storage.dashClockTz, 'Asia/Tokyo');
assert.equal(chooser.storage.dashHeaderClockUtc, '0');

// Official notices: text only, FDA view only, fda.gov links only.
const fda = load({ dashClockTz: 'America/New_York' });
const data = { status: 'partial', items: [
  { kind: 'recall', title: '<img src=x onerror=1>', url: 'https://www.fda.gov/safety/a',
    published_at: `${year}-07-01T02:30:00Z`, summary: 'Pumps recalled.' },
  { kind: 'press', title: 'Elsewhere', url: 'https://fda.gov.example.test/a', published_at: '', summary: '' },
] };
const host = fda.get('officialNotices');
fda.run("state.view = 'fda-agency'");
fda.ctx.setOfficialNotices('fda-agency', data);
assert.equal(host.hidden, false);
for (const words of ['From the U.S. FDA', 'Company recall notice · Jun 30, 22:30 EDT', '<img src=x onerror=1>',
  'could not be refreshed', 'does not mean the FDA ordered']) assert.ok(host.textContent.includes(words), words);
assert.ok(!host.textContent.includes('Elsewhere') && !host.innerHTML);
fda.run("state.view = ''");
fda.ctx.renderOfficialNotices();
assert.equal(host.hidden, true);
fda.run("state.view = 'fda-agency'");
fda.ctx.setOfficialNotices('', data);
assert.equal(host.hidden, true, 'another view’s notices are not shown');
