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
  const ids = {};
  const byId = id => (ids[id] ||= element());
  const context = vm.createContext({
    viewsById: {}, topicSearch: { value: '' },
    document: {
      getElementById: byId, createElement: element,
      querySelectorAll: selector => selector === '.topic-choice' ? choices : [],
    },
    localStorage: { getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value) },
  });
  vm.runInContext(controls, context);
  for (const id of ['ai', 'energy']) {
    const button = element();
    const name = element();
    name.className = 'view-pill-name';
    name.textContent = id;
    button.className = 'view-pill';
    button.appendChild(name);
    const choice = context.topicChoice({ id, name: id }, button);
    choice.querySelector = selector => selector === '.view-pill-name' ? name
      : choice.children.find(el => '.' + el.className === selector);
    choices.push(choice);
  }
  vm.runInContext('showTopics(topicTab)', context);
  return { tabs: ids, choices, search(value) { context.topicSearch.value = value; vm.runInContext('showTopics(topicTab)', context); } };
}
const initial = mount();
assert.equal(initial.tabs.allTopics.attrs['aria-pressed'], 'true');
initial.tabs.myTopics.click();
assert.deepEqual(initial.choices.map(c => c.hidden), [true, true]);
assert.equal(initial.tabs.topicEmpty.textContent, 'Star a topic to follow it.');
initial.tabs.allTopics.click();
initial.choices[1].querySelector('.topic-star').click();
const { tabs, choices } = mount();
assert.equal(tabs.myTopics.attrs['aria-pressed'], 'true');
assert.deepEqual(choices.map(c => c.hidden), [true, false]);
tabs.allTopics.click();
assert.deepEqual(choices.map(c => c.hidden), [false, false]);
tabs.myTopics.click();
choices[1].querySelector('.topic-star').click();
assert.deepEqual(choices.map(c => c.hidden), [true, true]);
assert.equal(tabs.topicEmpty.hidden, false);
tabs.trendingTopics.click();
assert.equal(tabs.topicEmpty.textContent, 'Trending needs current activity data.');
initial.search('ENER');
assert.deepEqual(initial.choices.map(c => c.hidden), [true, false]);
// On All, three characters also search stories and names, so only a shorter miss says nothing matched.
initial.search('missing');
assert.deepEqual(initial.choices.map(c => c.hidden), [true, true]);
assert.equal(initial.tabs.topicEmpty.hidden, true);
initial.search('zz');
assert.equal(initial.tabs.topicEmpty.hidden, false);
initial.search('');
assert.deepEqual(initial.choices.map(c => c.hidden), [false, false]);
