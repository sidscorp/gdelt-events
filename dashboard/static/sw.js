// GDELT Monitor service worker — instant app-shell open via stale-while-revalidate.
// Root HTML is network-first. Static assets refresh in the background.
// API/data requests always go to the network.
const CACHE = 'gdelt-shell-v86';
// Use the exact URLs requested by the dashboard. Cache matching includes the query.
const SHELL = [
  '/',
  '/static/manifest.json?v=2', '/static/favicon.svg?v=2',
  '/static/icon-192.png?v=2', '/static/icon-512.png?v=2',
  '/static/css/base.css?v=3', '/static/css/dashboard.css?v=54', '/static/css/daily.css?v=2',
  '/static/css/reading.css?v=2', '/static/js/reading.js?v=1',
  '/static/js/rum.js?v=18', '/static/js/dashboard.js?v=60', '/static/js/markdown.js?v=45',
];

// Version RSS discovery independently of the shell layout.
const SHELL_CACHE = CACHE + '-rss1-citations1';

self.addEventListener('install', (e) => {
  e.waitUntil(
    caches.open(SHELL_CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== SHELL_CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (e) => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);

  // Data + the SW itself: always network (fresh).
  if (url.pathname.startsWith('/api/') || url.pathname === '/sw.js') return;

  // Only clean Home can use the Home snapshot. Topic and filtered URLs
  // have their own server-rendered content and go straight to the network.
  if (req.mode === 'navigate') {
    if (url.pathname !== '/' || url.search) return;
    const network = fetch(req);
    // Keep revalidation alive even if the caller takes the 1.5s fallback.
    e.waitUntil(network.then(res => {
      if (res.status !== 200 || res.redirected) return;
      const copy = res.clone();
      return caches.open(SHELL_CACHE).then(cache => cache.put('/', copy));
    }).catch(() => {}));
    e.respondWith((async () => {
      try {
        return await Promise.race([
          network,
          new Promise((_, reject) => setTimeout(() => reject(new Error('shell-timeout')), 1500)),
        ]);
      } catch (_) {
        const cached = await caches.open(SHELL_CACHE).then(cache => cache.match('/')).catch(() => null);
        return cached && !cached.redirected ? cached : network;
      }
    })());
    return;
  }

  // Static assets: stale-while-revalidate.
  if (!url.pathname.startsWith('/static/')) return;
  e.respondWith(
    caches.open(SHELL_CACHE).then(async (cache) => {
      const cached = await cache.match(req);
      const network = fetch(req)
        .then((res) => { if (res && res.status === 200 && res.type === 'basic') cache.put(req, res.clone()); return res; })
        .catch(() => cached);
      return cached || network;
    })
  );
});
