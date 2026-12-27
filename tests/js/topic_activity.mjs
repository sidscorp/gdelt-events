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
      querySelector(selector) { return this.children.find(el => '.' + el.className === selector) || this.children.map(el => el.querySelector(selector)).find(Boolean); },
    };
  }
  const choices = [];
  const tabs = { allTopics: element(), myTopics: element(), topicEmpty: element() };
  const context = vm.createContext({
    topicSearch: {value: ''},
    document: {
      getElementById: id => tabs[id], createElement: element,
      querySelectorAll: selector => selector === '.topic-choice' ? choices : [],
    },
    localStorage: { getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value) },
  });
  vm.runInContext(controls, context);
  for (const id of ['ai', 'energy']) { const button = element(); const label = Object.assign(element(), {className: 'view-pill-name', textContent: id}); button.appendChild(label); choices.push(context.topicChoice({ id, name: id }, button)); }
  vm.runInContext('showTopics(onlyStarred)', context);
  return { tabs, choices, search(value) { context.topicSearch.value = value; vm.runInContext('showTopics(onlyStarred)', context); } };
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
initial.search('ENER');
assert.deepEqual(initial.choices.map(c => c.hidden), [true, false]);
initial.search('missing');
assert.equal(initial.tabs.topicEmpty.hidden, false);
initial.search('');
assert.deepEqual(initial.choices.map(c => c.hidden), [false, false]);
