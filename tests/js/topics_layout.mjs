import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..');
const src = fs.readFileSync(path.join(ROOT, 'dashboard', 'static', 'js', 'dashboard.js'), 'utf8');
const start = src.indexOf('// --- Topics layout: collapse, resize, persisted width');
const end = src.indexOf('let showCharts = false;', start);
assert.ok(start >= 0 && end > start, 'locate the shipped topics layout block');
const block = src.slice(start, end);

class ClassList {
  constructor() { this.values = new Set(); }
  add(name) { this.values.add(name); }
  remove(name) { this.values.delete(name); }
  contains(name) { return this.values.has(name); }
  toggle(name, force) {
    const on = force === undefined ? !this.values.has(name) : !!force;
    if (on) this.values.add(name); else this.values.delete(name);
    return on;
  }
}

function makeElement(id, width = 1104) {
  const listeners = {};
  const attrs = {};
  const styleValues = {};
  const el = {
    id, attrs, listeners, classList: new ClassList(), clientWidth: width, focused: false,
    style: {
      setProperty(name, value) { styleValues[name] = String(value); },
      getPropertyValue(name) { return styleValues[name] || ''; },
    },
    setAttribute(name, value) { attrs[name] = String(value); },
    getAttribute(name) { return attrs[name] ?? null; },
    addEventListener(type, fn) { listeners[type] = fn; },
    focus() { el.focused = true; },
    setPointerCapture() {},
    releasePointerCapture() {},
    fire(type, event = {}) {
      event.preventDefault = event.preventDefault || (() => {});
      if (listeners[type]) return listeners[type](event);
    },
  };
  return el;
}

function setup(storage = new Map()) {
  const layout = makeElement('layout');
  const resizer = makeElement('topicsResizer');
  const collapse = makeElement('topicsCollapse');
  const reveal = makeElement('topicsReveal');
  const windowListeners = {};
  const localStorage = {
    getItem(key) { return storage.has(key) ? storage.get(key) : null; },
    setItem(key, value) { storage.set(key, String(value)); },
  };
  const context = vm.createContext({
    Number, Math, String, JSON, console, localStorage,
    window: { addEventListener(type, fn) { windowListeners[type] = fn; } },
    document: {
      querySelector(selector) { return selector === '.dashboard-layout' ? layout : null; },
      getElementById(id) {
        return { topicsResizer: resizer, topicsCollapse: collapse, topicsReveal: reveal }[id] || null;
      },
    },
  });
  vm.runInContext(block, context);
  return { layout, resizer, collapse, reveal, storage, windowListeners };
}

const storage = new Map();
const t = setup(storage);
assert.equal(t.layout.style.getPropertyValue('--topics-width'), '368px');
assert.equal(t.resizer.getAttribute('aria-valuenow'), '368');
assert.equal(t.resizer.getAttribute('aria-valuemin'), '272');
assert.equal(t.resizer.getAttribute('aria-valuemax'), '544');
assert.equal(t.layout.classList.contains('topics-collapsed'), false);
assert.equal(t.collapse.getAttribute('aria-expanded'), 'true');
assert.equal(t.reveal.getAttribute('aria-expanded'), 'true');

t.collapse.fire('click');
assert.equal(t.layout.classList.contains('topics-collapsed'), true);
assert.equal(t.collapse.getAttribute('aria-expanded'), 'false');
assert.equal(t.reveal.getAttribute('aria-expanded'), 'false');
assert.equal(t.reveal.focused, true, 'collapsing moves focus to the reveal tab');
assert.equal(storage.get('gdelt-topics-collapsed'), '1');
t.reveal.fire('click');
assert.equal(t.layout.classList.contains('topics-collapsed'), false);
assert.equal(t.collapse.getAttribute('aria-expanded'), 'true');
assert.equal(t.reveal.getAttribute('aria-expanded'), 'true');
assert.equal(t.collapse.focused, true, 'expanding moves focus to the collapse button');
assert.equal(storage.get('gdelt-topics-collapsed'), '0');

t.collapse.fire('keydown', { key: 'Enter' }); // not a separator key
t.resizer.fire('keydown', { key: 'ArrowLeft' });
assert.equal(t.layout.style.getPropertyValue('--topics-width'), '384px');
assert.equal(storage.get('gdelt-topics-width'), '384');
t.resizer.fire('keydown', { key: 'ArrowRight' });
assert.equal(t.layout.style.getPropertyValue('--topics-width'), '368px');
t.resizer.fire('keydown', { key: 'Home' });
assert.equal(t.layout.style.getPropertyValue('--topics-width'), '272px');
t.resizer.fire('keydown', { key: 'End' });
assert.equal(t.layout.style.getPropertyValue('--topics-width'), '544px');
t.resizer.fire('dblclick');
assert.equal(t.layout.style.getPropertyValue('--topics-width'), '368px');

// Drag the divider left to widen topics, then right past the minimum.
t.resizer.fire('pointerdown', { pointerId: 1, clientX: 500, button: 0 });
assert.equal(t.layout.classList.contains('is-resizing'), true);
t.resizer.fire('pointermove', { pointerId: 1, clientX: 450 });
assert.equal(t.layout.style.getPropertyValue('--topics-width'), '418px');
t.resizer.fire('pointerup', { pointerId: 1, clientX: 450 });
assert.equal(t.layout.classList.contains('is-resizing'), false);
assert.equal(storage.get('gdelt-topics-width'), '418');
t.resizer.fire('pointerdown', { pointerId: 2, clientX: 500, button: 0 });
t.resizer.fire('pointermove', { pointerId: 2, clientX: 668 });
assert.equal(t.layout.style.getPropertyValue('--topics-width'), '272px', 'drag clamps at minimum');
t.resizer.fire('pointermove', { pointerId: 2, clientX: 1000 });
assert.equal(t.layout.classList.contains('topics-collapsed'), true);
assert.equal(storage.get('gdelt-topics-width'), '418');
t.reveal.fire('click');
t.resizer.fire('pointercancel', { pointerId: 2 });

// A narrower container clamps the rendered width without overwriting preference.
t.resizer.fire('dblclick');
t.resizer.fire('keydown', { key: 'End' });
assert.equal(storage.get('gdelt-topics-width'), '544');
t.layout.clientWidth = 900; // max = 900 - 448 = 452
t.windowListeners.resize();
assert.equal(t.layout.style.getPropertyValue('--topics-width'), '452px');
assert.equal(storage.get('gdelt-topics-width'), '544');
t.layout.clientWidth = 1104;
t.windowListeners.resize();
assert.equal(t.layout.style.getPropertyValue('--topics-width'), '544px');

// Stored preferences restore on the next load.
const restored = setup(new Map([['gdelt-topics-width', '420'], ['gdelt-topics-collapsed', '1']]));
assert.equal(restored.layout.style.getPropertyValue('--topics-width'), '420px');
assert.equal(restored.layout.classList.contains('topics-collapsed'), true);
assert.equal(restored.reveal.getAttribute('aria-expanded'), 'false');

process.stdout.write('{"topics_layout":"ok"}');
