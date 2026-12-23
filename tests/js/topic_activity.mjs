import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const src = fs.readFileSync(new URL('../../dashboard/static/js/dashboard.js', import.meta.url), 'utf8');
const controls = src.slice(src.indexOf('const STAR_KEY'), src.indexOf('async function fetchViews'));
const storage = new Map();
function mount() {
  function element() {
    return {
      attrs: {}, children: [], dataset: {},
      appendChild(child) { this.children.push(child); },
      setAttribute(key, value) { this.attrs[key] = value; },
      addEventListener(event, handler) { this[event] = handler; },
      querySelector(selector) { return this.children.find(el => '.' + el.className === selector); },
    };
  }
  const choices = [];
  const tabs = { allTopics: element(), myTopics: element() };
  const context = vm.createContext({
    document: {
      getElementById: id => tabs[id], createElement: element,
      querySelectorAll: selector => selector === '.topic-choice' ? choices : [],
    },
    localStorage: { getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value) },
  });
  vm.runInContext(controls, context);
  for (const id of ['ai', 'energy']) choices.push(context.topicChoice({ id, name: id }, element()));
  vm.runInContext('showTopics(onlyStarred)', context);
  return { tabs, choices };
}
const initial = mount();
assert.equal(initial.tabs.myTopics.disabled, true);
initial.choices[1].querySelector('.topic-star').click();
const { tabs, choices } = mount();
assert.equal(tabs.myTopics.attrs['aria-pressed'], 'true');
assert.deepEqual(choices.map(c => c.hidden), [true, false]);
tabs.allTopics.click();
assert.deepEqual(choices.map(c => c.hidden), [false, false]);
tabs.myTopics.click();
choices[1].querySelector('.topic-star').click();
assert.equal(tabs.myTopics.disabled, true);
assert.deepEqual(choices.map(c => c.hidden), [false, false]);
