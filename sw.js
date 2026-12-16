/* Daily Marrow+ service worker: bounded offline reading cache. */
const SHELL_CACHE = 'dm-shell-v2';
const DATA_CACHE = 'dm-data-v2';
const STATIC_CACHE = 'dm-static-v2';
const MAX_DATA_ENTRIES = 200;
const DATA_PATHS = [
  /^\/api\/edition$/,
  /^\/edition\.json$/,
  /^\/api\/saved$/,
  /^\/api\/archive$/,
  /^\/api\/search$/,
  /^\/api\/article\/[A-Fa-f0-9]+$/,
  /^\/api\/podcast\/[A-Fa-f0-9]+$/,
  /^\/read$/,
  /^\/weather\.json$/,
  /^\/api\/weather$/,
  /^\/diversions\.json$/
];
const NEVER_CACHE = [
  /^\/api\/admin\//,
  /^\/api\/tasks/,
  /^\/api\/account\//,
  /^\/api\/refresh/,
  /^\/api\/abs\//,
  /^\/api\/asr\//,
  /^\/api\/llm\//,
  /^\/api\/diagnostics/
];
const AUTH_TRANSITIONS = new Set([
  '/logout', '/api/logout', '/api/settings/logout',
  '/login', '/api/login', '/api/settings/login',
  '/api/account/sessions/revoke', '/api/account/sessions/revoke-all'
]);
const STATIC_PATHS = /^(\/fonts\/|\/favicon|\/apple-touch-icon|\/assets\/|\/diversions\/img\/)/;

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(STATIC_CACHE)
      .then((cache) => cache.addAll([
        '/manifest.webmanifest',
        '/favicon.svg',
        '/apple-touch-icon.png'
      ]).catch(() => {}))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys.filter((key) => key.startsWith('dm-') &&
          key !== SHELL_CACHE && key !== DATA_CACHE && key !== STATIC_CACHE)
          .map((key) => caches.delete(key))
      ))
      .then(() => self.clients.claim())
  );
});

async function clearDataCaches() {
  await Promise.all([caches.delete(DATA_CACHE), caches.delete(SHELL_CACHE)]);
}

self.addEventListener('message', (event) => {
  if (event.data && event.data.type === 'clear-cache') {
    event.waitUntil(clearDataCaches());
  }
});

function cacheable(response) {
  return !!(response && response.ok && response.type === 'basic' && !response.redirected);
}

async function pruneDataCache(cache) {
  const keys = await cache.keys();
  if (keys.length <= MAX_DATA_ENTRIES) return;
  for (const key of keys.slice(0, keys.length - MAX_DATA_ENTRIES)) {
    await cache.delete(key);
  }
}

async function networkFirst(request, cacheName, navigation) {
  const cache = await caches.open(cacheName);
  try {
    const response = await fetch(request);
    if (response && response.status === 401) {
      await clearDataCaches();
      return response;
    }
    if (cacheable(response)) {
      try {
        await cache.put(request, response.clone());
        if (cacheName === DATA_CACHE) await pruneDataCache(cache);
      } catch (err) {}
    }
    return response;
  } catch (err) {
    let cached = await cache.match(request);
    const url = new URL(request.url);
    if (!cached && (url.pathname === '/api/saved' || url.pathname === '/api/archive')) {
      cached = await cache.match(request, {ignoreSearch: true});
    }
    if (cached) return cached;
    if (navigation) {
      const shell = (await cache.match('/')) || (await cache.match('/login'));
      if (shell) return shell;
    } else {
      return new Response(JSON.stringify({
        ok: false, error: 'Offline — cached data is not available.'
      }), {status: 503, headers: {'Content-Type': 'application/json; charset=utf-8'}});
    }
    throw err;
  }
}

async function cacheFirst(request, cacheName) {
  const cache = await caches.open(cacheName);
  const cached = await cache.match(request);
  if (cached) return cached;
  try {
    const response = await fetch(request);
    if (cacheable(response)) {
      try { await cache.put(request, response.clone()); } catch (err) {}
    }
    return response;
  } catch (err) {
    const fallback = await cache.match(request);
    if (fallback) return fallback;
    return new Response('', {status: 504, statusText: 'Offline'});
  }
}

self.addEventListener('fetch', (event) => {
  const request = event.request;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  if (request.method !== 'GET') {
    if (AUTH_TRANSITIONS.has(url.pathname)) {
      event.respondWith((async () => {
        try {
          return await fetch(request);
        } finally {
          await clearDataCaches();
        }
      })());
    }
    return;
  }
  if (request.headers.has('range')) return;
  if (['/sw.js', '/healthz', '/readyz'].includes(url.pathname)) return;
  if (url.pathname === '/manifest.webmanifest') {
    event.respondWith(networkFirst(request, STATIC_CACHE, false));
    return;
  }
  if (request.mode === 'navigate') {
    event.respondWith(networkFirst(request, SHELL_CACHE, true));
    return;
  }
  if (DATA_PATHS.some((rx) => rx.test(url.pathname)) &&
      !NEVER_CACHE.some((rx) => rx.test(url.pathname))) {
    event.respondWith(networkFirst(request, DATA_CACHE, false));
    return;
  }
  if (STATIC_PATHS.test(url.pathname)) {
    event.respondWith(cacheFirst(request, STATIC_CACHE));
  }
});
