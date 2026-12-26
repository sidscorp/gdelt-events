import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

// Exercise the installed fetch handler with a memory cache and a controllable network.
const handlers = {};
const home = 'https://example.test/';
const storage = new Map();
const key = request => new URL(request.url || request, home).href;
const cache = {
  async match(request) { return storage.get(key(request))?.clone(); },
  async put(request, response) { storage.set(key(request), response); },
};
let network;
let timeout;
const worker = fs.readFileSync(new URL('../../dashboard/static/sw.js', import.meta.url), 'utf8');
vm.runInNewContext(worker, {
  self: { addEventListener(type, listener) { handlers[type] = listener; } },
  URL, caches: { open: async () => cache },
  fetch: () => network(),
  setTimeout(fn, delay) {
    assert.equal(delay, 1500);
    timeout = fn;
  },
});

function navigate(path, fetchResult) {
  network = fetchResult;
  const pending = [];
  let response;
  handlers.fetch({
    request: { mode: 'navigate', method: 'GET', url: new URL(path, home).href },
    respondWith(result) { response = result; },
    waitUntil(result) { pending.push(result); },
  });
  // A navigation the worker leaves alone goes directly to the network.
  return { response: response || fetchResult(), finished: Promise.all(pending) };
}
async function visit(path, fetchResult) {
  const { response, finished } = navigate(path, fetchResult);
  const html = await (await response).text();
  await finished;
  return html;
}
const offline = async () => { throw new Error('offline'); };
const html = body => async () => new Response(body);

assert.equal(await visit('/', html('World news')), 'World news');
for (const path of ['/?view=europe', '/?tab=radar', '/?view=public-health&tab=radar', '/?q=cities', '/?hours=3', '/about']) {
  assert.equal(await visit(path, html('Other page')), 'Other page');
  assert.equal(await visit('/', offline), 'World news', path + ' replaced offline Home');
}

// Timeout serves Home immediately. The worker must finish caching the late response.
let release;
const slow = navigate('/', () => new Promise(resolve => { release = resolve; }));
await new Promise(resolve => setImmediate(resolve));
timeout();
assert.equal(await (await slow.response).text(), 'World news');
release(new Response('Updated world news'));
await slow.finished;
assert.equal(await visit('/', offline), 'Updated world news');

// A successful redirect to another page must never become Home.
const redirected = new Response('Sign in');
Object.defineProperty(redirected, 'redirected', { value: true });
assert.equal(await visit('/', async () => redirected), 'Sign in');
assert.equal(await visit('/', offline), 'Updated world news');
