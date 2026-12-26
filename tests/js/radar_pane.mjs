import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..');
const src = fs.readFileSync(path.join(ROOT, 'dashboard', 'static', 'js', 'dashboard.js'), 'utf8');
const start = src.indexOf('function radarPilotViews()');
const end = src.indexOf('function syncFeedControls()', start);
assert.ok(start >= 0 && end > start, 'locate Under the Radar client block');
const block = src.slice(start, end);

class ClassList {
  constructor() { this.values = new Set(); }
  contains(name) { return this.values.has(name); }
  toggle(name, force) {
    const on = force === undefined ? !this.values.has(name) : !!force;
    if (on) this.values.add(name); else this.values.delete(name);
    return on;
  }
}

function makeEl(tag = 'div') {
  const attrs = {};
  const listeners = {};
  const children = [];
  let _innerHTML = '';
  return {
    tagName: tag.toUpperCase(),
    attrs, listeners, children,
    classList: new ClassList(),
    className: '',
    textContent: '',
    hidden: false,
    focusedOpts: null,
    get innerHTML() { return _innerHTML; },
    set innerHTML(v) { _innerHTML = v; if (v === '') children.length = 0; },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return attrs[k] ?? null; },
    addEventListener(type, fn) { listeners[type] = fn; },
    appendChild(child) { children.push(child); return child; },
    focus(opts) { this.focusedOpts = opts || {}; },
    fire(type, ev = {}) {
      ev.preventDefault = ev.preventDefault || (() => {});
      return listeners[type]?.(ev);
    },
  };
}

function makeEnv(fetchImpl, storage = new Map()) {
  const tabCount = makeEl('span');
  const teaser = makeEl('button');
  const age = makeEl('span');
  const topicName = makeEl('span');
  const list = makeEl('ol');
  const empty = makeEl('div');
  const foot = makeEl('div');
  const pilot = makeEl('p');
  pilot.dataset = { views: JSON.stringify(['', 'semiconductors']) };
  const elements = {
    radarTabCount: tabCount,
    radarTeaser: teaser,
    radarAge: age,
    radarTopicName: topicName,
    radarList: list,
    radarEmpty: empty,
    radarFoot: foot,
    radarPilot: pilot,
  };
  const localStorage = {
    getItem(k) { return storage.has(k) ? storage.get(k) : null; },
    setItem(k, v) { storage.set(k, String(v)); },
  };
  const ctx = vm.createContext({
    AbortController, Date, Math, String, JSON, console, encodeURIComponent,
    localStorage, fetch: fetchImpl,
    currentViewName: () => 'Semiconductors',
    document: {
      getElementById(id) { return elements[id] || null; },
      createElement(tag) { return makeEl(tag); },
    },
  });
  vm.runInContext(block, ctx);
  return { ctx, tabCount, teaser, age, topicName, list, empty, foot, storage };
}

// 1. Safe URL guard
const env = makeEnv(async () => ({ ok: true, json: async () => ({ picks: [] }) }));
assert.equal(env.ctx.radarItemUrl('/event/c_123'), '/event/c_123');
assert.equal(env.ctx.radarItemUrl('https://example.test/a'), 'https://example.test/a');
assert.equal(env.ctx.radarItemUrl('javascript:alert(1)'), '#');
assert.equal(env.ctx.radarItemUrl('//evil.test/x'), '#');

// 2. Editorial rendering + live tab count badge + Main Stories teaser + race cancellation
let resolvers = [];
const raceEnv = makeEnv((url, opts) => new Promise((resolve, reject) => {
  opts?.signal?.addEventListener('abort', () => {
    const err = new Error('aborted');
    err.name = 'AbortError';
    reject(err);
  });
  resolvers.push({ url, resolve });
}));

const p1 = raceEnv.ctx.renderRadar('semiconductors');
assert.equal(raceEnv.empty.hidden, false);
assert.match(raceEnv.empty.textContent, /Loading/);

const p2 = raceEnv.ctx.renderRadar('');
resolvers[1].resolve({
  ok: true,
  json: async () => ({
    mode: 'editorial',
    generated_at: new Date().toISOString().replace('T', ' ').slice(0, 19),
    picks: [
      {
        title: 'Subsea cable delay',
        why: 'Converter lead times stretch to 28 months.',
        url: 'https://grid.test/subsea',
        outlet: 'Grid Weekly',
        estimated_original_reports: 2,
      },
      {
        title: 'Internal cluster',
        why: 'Clustered event stays in-app.',
        url: '/event/c_9',
        outlet: 'Tech Wire',
        estimated_original_reports: 1,
      },
    ],
  }),
});
await Promise.all([p1, p2]);
assert.equal(raceEnv.list.children.length, 2);
assert.equal(raceEnv.tabCount.textContent, '2');
assert.equal(raceEnv.tabCount.hidden, false);
assert.equal(raceEnv.teaser.hidden, false);
assert.match(raceEnv.teaser.innerHTML, /2 niche developments/);
const extLink = raceEnv.list.children[0].children[0];
assert.equal(extLink.target, '_blank');
assert.equal(extLink.rel, 'noopener noreferrer');
assert.equal(raceEnv.list.children[0].children[1].textContent, 'Converter lead times stretch to 28 months.');
const intLink = raceEnv.list.children[1].children[0];
assert.equal(intLink.target, undefined);
assert.match(raceEnv.foot.textContent, /Editorial/);

// 3. Empty picks shows count=0 (muted) and hides teaser
const emptyEnv = makeEnv(async () => ({ ok: true, json: async () => ({ mode: 'editorial', picks: [] }) }));
await emptyEnv.ctx.renderRadar('semiconductors');
assert.equal(emptyEnv.tabCount.textContent, '0');
assert.equal(emptyEnv.tabCount.classList.contains('is-empty'), true);
assert.equal(emptyEnv.teaser.hidden, true);
assert.doesNotMatch(emptyEnv.foot.textContent, /pilot/i);

// 4. Error resets lastRadarView and hides count/teaser so retry is possible
const errEnv = makeEnv(async () => ({ ok: false, status: 503 }));
vm.runInContext("lastRadarView = 'semiconductors'", errEnv.ctx);
await errEnv.ctx.renderRadar('semiconductors');
assert.equal(vm.runInContext('lastRadarView', errEnv.ctx), null);
assert.equal(errEnv.tabCount.hidden, true);
assert.equal(errEnv.teaser.hidden, true);
assert.match(errEnv.empty.textContent, /unavailable/);
console.log(JSON.stringify({ radar_pane: 'ok' }));
