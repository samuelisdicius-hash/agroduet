// SPDX-License-Identifier: Apache-2.0
/*
 * AgroDuet service worker (classic script).
 *
 *  - App shell: precached at install (versioned cache name), served cache-first.
 *  - Navigations: network-first with a short timeout, falling back to the cached index.html.
 *  - Data (GET /api/v1/* and the ?mock=1 files under mock/): stale-while-revalidate.
 *    Every stored response gets an `X-AgroDuet-Fetched-At` header (time of the network fetch);
 *    responses served from the cache get `X-AgroDuet-Cache: hit`, so the UI can show how old the
 *    data is. When a background revalidation stored newer data, open pages receive a
 *    `DATA_UPDATED` message.
 *  - Outbox: observations queued in IndexedDB (see src/outbox-core.js) are POSTed when the page
 *    asks (`FLUSH_OUTBOX`, sent on the window 'online' event) and on Background Sync
 *    (tag `agroduet-outbox`) where the browser supports it.
 *
 * Bump VERSION whenever a file of the app shell changes; old caches are deleted on activate.
 */
'use strict';

importScripts('src/outbox-core.js');

const VERSION = '0.1.0-20261130.4';
const SHELL_CACHE = `agroduet-shell-${VERSION}`;
const RUNTIME_CACHE = `agroduet-runtime-${VERSION}`;
/** Data cache is versioned by its storage format only, so saved field data survives app updates. */
const DATA_CACHE = 'agroduet-data-v1';
const MAX_DATA_ENTRIES = 300;
const NAV_TIMEOUT_MS = 4000;
const SYNC_TAG = 'agroduet-outbox';
/** Same-origin REST API prefix (docs/CONTRACT.md). */
const API_PREFIX = '/api/v1/';

/** App shell, relative to the service worker scope. Keep in sync with the files in pwa/. */
const SHELL = [
  'index.html',
  'styles.css',
  'manifest.webmanifest',
  'src/app.js',
  'src/api.js',
  'src/banners.js',
  'src/dom.js',
  'src/economics.js',
  'src/i18n.js',
  'src/icons.js',
  'src/map.js',
  'src/outbox.js',
  'src/outbox-core.js',
  'src/settings.js',
  'src/views/common.js',
  'src/views/fieldList.js',
  'src/views/fieldView.js',
  'src/views/riskCard.js',
  'src/views/scout.js',
  'src/views/settingsView.js',
  'src/views/why.js',
  'i18n/en.json',
  'i18n/de.json',
  'i18n/lt.json',
  'i18n/el.json',
  'icons/icon.svg',
  'icons/icon-192.png',
  'icons/icon-512.png',
  'icons/icon-maskable-512.png',
  'vendor/leaflet/leaflet.js',
  'vendor/leaflet/leaflet.css',
  'vendor/leaflet/images/layers.png',
  'vendor/leaflet/images/layers-2x.png',
  'vendor/leaflet/images/marker-icon.png',
  'vendor/leaflet/images/marker-icon-2x.png',
  'vendor/leaflet/images/marker-shadow.png',
];

const SCOPE = self.registration.scope;
const MOCK_PREFIX = new URL('mock/', SCOPE).pathname;
const INDEX_URL = new URL('index.html', SCOPE).href;
/**
 * App-shell lookups ignore `Vary`. A server or CDN may answer static files with e.g. `Vary: Origin`;
 * Chrome sends `Origin` with module-script requests but not with the precache requests made at install,
 * so a Vary-aware lookup missed the precached modules and the app could not start offline (defect D1).
 * The content of a static file does not depend on such request headers, so ignoring Vary is safe.
 */
const SHELL_MATCH = { ignoreVary: true };

self.addEventListener('install', (event) => {
  event.waitUntil((async () => {
    const cache = await caches.open(SHELL_CACHE);
    // cache: 'reload' bypasses the HTTP cache so a new VERSION always gets fresh files.
    await cache.addAll(SHELL.map((path) => new Request(new URL(path, SCOPE).href, { cache: 'reload' })));
  })());
});

self.addEventListener('activate', (event) => {
  event.waitUntil((async () => {
    const keep = new Set([SHELL_CACHE, RUNTIME_CACHE, DATA_CACHE]);
    const names = await caches.keys();
    await Promise.all(names
      .filter((name) => name.startsWith('agroduet-') && !keep.has(name))
      .map((name) => caches.delete(name)));
    await self.clients.claim();
  })());
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;            // POSTs go to the network; the outbox handles retries
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;  // e.g. OpenStreetMap tiles: browser default
  if (url.pathname.startsWith(API_PREFIX) || url.pathname.startsWith(MOCK_PREFIX)) {
    event.respondWith(dataStrategy(event));
  } else if (req.mode === 'navigate') {
    event.respondWith(navigationStrategy(req));
  } else {
    event.respondWith(shellStrategy(req));
  }
});

/**
 * Network-first for page navigations (so a deployed update is visible), cached shell offline.
 * @param {Request} req
 * @returns {Promise<Response>}
 */
async function navigationStrategy(req) {
  try {
    return await withTimeout(fetch(req), NAV_TIMEOUT_MS);
  } catch (err) {
    const cached = await caches.match(INDEX_URL, SHELL_MATCH);
    return cached || new Response('<!doctype html><title>AgroDuet</title><p>Offline and not yet installed.</p>',
      { status: 503, headers: { 'Content-Type': 'text/html; charset=utf-8' } });
  }
}

/**
 * Cache-first for the app shell and other static same-origin files.
 * @param {Request} req
 * @returns {Promise<Response>}
 */
async function shellStrategy(req) {
  const cached = await caches.match(req, SHELL_MATCH);
  if (cached) return cached;
  try {
    const resp = await fetch(req);
    if (resp.ok && resp.type === 'basic') {
      const cache = await caches.open(RUNTIME_CACHE);
      await cache.put(req, resp.clone());
    }
    return resp;
  } catch (err) {
    return new Response('', { status: 504, statusText: 'Offline' });
  }
}

/**
 * Stale-while-revalidate for data. A request carrying `X-AgroDuet-Cache-Only: 1` is answered
 * from the cache without a background fetch (used by the page to re-render after DATA_UPDATED).
 * @param {FetchEvent} event
 * @returns {Promise<Response>}
 */
async function dataStrategy(event) {
  const req = event.request;
  const cache = await caches.open(DATA_CACHE);
  // Entries are stored under the bare URL; ignoreVary avoids misses caused by e.g. "Vary: Accept".
  const cached = await cache.match(req.url, { ignoreVary: true });
  if (cached && req.headers.get('X-AgroDuet-Cache-Only') === '1') {
    return withHeaders(cached, { 'X-AgroDuet-Cache': 'hit' });
  }
  // Clone BEFORE the cached body is streamed to the page: a used body cannot be cloned later,
  // and the comparison copy tells whether the revalidated data really changed.
  const network = fetchAndStore(req, cache, cached ? cached.clone() : undefined);
  if (cached) {
    event.waitUntil(network.catch(() => null));
    return withHeaders(cached, { 'X-AgroDuet-Cache': 'hit' });
  }
  try {
    return await network;
  } catch (err) {
    return new Response(JSON.stringify({ detail: 'offline and no saved copy of this data', offline: true }), {
      status: 503,
      headers: { 'Content-Type': 'application/json', 'X-AgroDuet-Cache': 'offline' },
    });
  }
}

/**
 * Fetch from the network; store successful responses stamped with the fetch time.
 * @param {Request} req
 * @param {Cache} cache
 * @param {Response|undefined} cached  previous cached response (to detect changes)
 * @returns {Promise<Response>} the network response (stamped) for the page
 */
async function fetchAndStore(req, cache, cached) {
  const resp = await fetch(req.url, { headers: { Accept: 'application/json' }, cache: 'no-store', credentials: 'same-origin' });
  if (!resp.ok) return resp;                       // errors (e.g. 404 "no card") are not cached
  const fetchedAt = new Date().toISOString();
  const body = await resp.arrayBuffer();
  const headers = new Headers(resp.headers);
  headers.set('X-AgroDuet-Fetched-At', fetchedAt);
  await cache.put(req.url, new Response(body.slice(0), { status: resp.status, statusText: resp.statusText, headers }));
  await trimCache(cache, MAX_DATA_ENTRIES);
  if (cached) {
    const changed = await bodyChanged(cached, body);
    await notifyClients({ type: 'DATA_UPDATED', url: req.url, fetchedAt, changed });
  }
  headers.set('X-AgroDuet-Cache', 'network');
  return new Response(body, { status: resp.status, statusText: resp.statusText, headers });
}

/**
 * Compare a cached JSON body with a new one, ignoring the volatile top-level `generated_at`.
 * @param {Response} cachedResp
 * @param {ArrayBuffer} newBody
 * @returns {Promise<boolean>}
 */
async function bodyChanged(cachedResp, newBody) {
  try {
    const before = canonical(await cachedResp.text());
    const after = canonical(new TextDecoder().decode(newBody));
    return before !== after;
  } catch (err) {
    return true;   // cannot compare: let the page decide (it re-renders only if untouched)
  }
}

/** @param {string} text @returns {string} */
function canonical(text) {
  try {
    const obj = JSON.parse(text);
    if (obj && typeof obj === 'object' && !Array.isArray(obj)) delete obj.generated_at;
    return JSON.stringify(obj);
  } catch (err) {
    return text;
  }
}

/**
 * Copy a response with extra headers.
 * @param {Response} resp
 * @param {Object<string,string>} extra
 * @returns {Response}
 */
function withHeaders(resp, extra) {
  const headers = new Headers(resp.headers);
  for (const [k, v] of Object.entries(extra)) headers.set(k, v);
  return new Response(resp.body, { status: resp.status, statusText: resp.statusText, headers });
}

/** Delete the oldest entries (insertion order) above `max`. */
async function trimCache(cache, max) {
  const keys = await cache.keys();
  for (let i = 0; i < keys.length - max; i += 1) await cache.delete(keys[i]);
}

/** Reject after `ms` milliseconds unless `promise` settles first. */
function withTimeout(promise, ms) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('timeout')), ms);
    promise.then((v) => { clearTimeout(timer); resolve(v); }, (e) => { clearTimeout(timer); reject(e); });
  });
}

/** Post a message to every window client controlled by this worker. */
async function notifyClients(msg) {
  const list = await self.clients.matchAll({ type: 'window' });
  for (const client of list) client.postMessage(msg);
}

/**
 * Replay the outbox and tell open pages about the result.
 * @returns {Promise<{sent: number, failed: number, rejected: number, pending: number}>}
 */
async function flushOutbox() {
  const result = await self.AgroDuetOutbox.flush();
  await notifyClients(Object.assign({ type: 'OUTBOX_CHANGED' }, result));
  return result;
}

self.addEventListener('sync', (event) => {
  if (event.tag !== SYNC_TAG) return;
  event.waitUntil(flushOutbox().then((res) => {
    // Rejecting asks the browser to retry the sync later (with its own back-off).
    if (res.pending > 0) throw new Error(`${res.pending} observation(s) still pending`);
  }));
});

self.addEventListener('message', (event) => {
  const msg = event.data || {};
  const reply = (payload) => { if (event.ports && event.ports[0]) event.ports[0].postMessage(payload); };
  if (msg.type === 'SKIP_WAITING') {
    self.skipWaiting();
  } else if (msg.type === 'FLUSH_OUTBOX') {
    event.waitUntil(flushOutbox().then(reply, (err) => reply({ error: String(err && err.message ? err.message : err) })));
  } else if (msg.type === 'GET_VERSION') {
    reply({ version: VERSION, shellCache: SHELL_CACHE, dataCache: DATA_CACHE });
  } else if (msg.type === 'CLEAR_DATA') {
    event.waitUntil(caches.delete(DATA_CACHE).then((ok) => reply({ cleared: ok })));
  }
});
