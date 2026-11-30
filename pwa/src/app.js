// SPDX-License-Identifier: Apache-2.0
/**
 * AgroDuet PWA entry point: settings, i18n, hash router, offline/stale banners, service-worker
 * registration (app-shell precache + stale-while-revalidate data cache) and outbox replay.
 *
 * Routes:  #/ (field list)   #/field/{id}?date=YYYY-MM-DD   #/scout[/{id}]   #/settings
 * Data:    same-origin /api/v1 (default) or ?mock=1 for the illustrative files in mock/.
 * @module app
 */
import { h } from './dom.js';
import { icon } from './icons.js';
import { loadLanguage, detectLang, setEngineCatalog, getLang, t, fmtDateTime } from './i18n.js';
import { loadSettings, saveSettings, applyDisplaySettings } from './settings.js';
import { DataClient } from './api.js';
import { overrideParams } from './economics.js';
import { setBanner, clearBanner } from './banners.js';
import { countPending, requestFlush, registerBackgroundSync, askServiceWorker } from './outbox.js';
import { renderFieldList } from './views/fieldList.js';
import { renderFieldView } from './views/fieldView.js';
import { renderScout } from './views/scout.js';
import { renderSettings } from './views/settingsView.js';
import { openWhy, closeWhy } from './views/why.js';
import { messageBox, mockLabel } from './views/common.js';

export const APP_VERSION = '0.1.0';
/** Cached data younger than this is not announced as "saved data" while online. */
const FRESH_MS = 5 * 60 * 1000;
const RETRY_DELAYS_S = [5, 15, 30, 60];

const state = {
  settings: loadSettings(),
  mock: new URLSearchParams(window.location.search).get('mock') === '1',
  mockServerSeen: false,
  /** @type {DataClient|null} */
  client: null,
  date: null,
  /** last known Zadoks per field (prefills the scouting form) */
  lastZadoks: {},
  outboxCount: 0,
  /** every data URL fetched in this session (re-fetched once the service worker takes control) */
  seenDataUrls: new Set(),
  updateNetworkStatus: () => {},
};

let routeToken = 0;
let view = newViewState();
/**
 * Latest DATA_UPDATED per URL. The worker's background revalidation can finish before the page has
 * registered the cached response it is still parsing; onMeta() checks this map to catch that case.
 * @type {Map<string, {fetchedAt: Date, changed: boolean}>}
 */
const recentUpdates = new Map();
let hadController = Boolean(navigator.serviceWorker && navigator.serviceWorker.controller);
let reloadOnControllerChange = false;
let retryTimer = null;
let retryIndex = 0;
let rerenderTimer = null;

function newViewState() {
  return { dataUrls: new Set(), metas: [], cards: [], interacted: false, cleanups: [] };
}

/** API base from <meta name="agroduet-api-base"> (default /api/v1). */
function apiBase() {
  const meta = document.querySelector('meta[name="agroduet-api-base"]');
  return (meta && meta.getAttribute('content')) || '/api/v1';
}

async function boot() {
  // Listen to the service worker FIRST: the browser starts delivering worker messages at
  // DOMContentLoaded, while boot() is still awaiting; a message without a listener is lost.
  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.addEventListener('message', onServiceWorkerMessage);
    navigator.serviceWorker.addEventListener('controllerchange', onControllerChange);
  }
  applyDisplaySettings(state.settings);
  state.client = new DataClient({
    mock: state.mock,
    apiBase: apiBase(),
    onFetch: (meta) => {
      state.seenDataUrls.add(meta.url);
      if (meta.mockServer && !state.mockServerSeen) { state.mockServerSeen = true; refreshMockBanner(); }
    },
    // the server computes the economics with the user's own price / cost (API mode)
    riskCardParams: () => overrideParams(state.settings),
  });
  await loadLanguage(state.settings.lang || detectLang());
  setEngineCatalog(await state.client.engineCatalog(getLang()));
  decorateStatic();
  translateStatic();
  refreshMockBanner();
  setupSkipLink();
  setupNetworkStatus();
  setupInteractionTracking();
  window.addEventListener('hashchange', () => route());
  await route({ initial: true });
  setupServiceWorker();
  await refreshOutbox();
  if (navigator.onLine && state.outboxCount > 0) triggerFlush();
  window.AgroDuet = { version: APP_VERSION, state };
}

/* ------------------------------------------------------------------ routing */

function parseHash() {
  const raw = window.location.hash.startsWith('#/') ? window.location.hash.slice(2) : '';
  const [path, query] = raw.split('?');
  return { parts: path.split('/').filter(Boolean), params: new URLSearchParams(query || '') };
}

/**
 * Render the view for the current hash.
 * @param {{initial?: boolean, cacheOnly?: boolean, keepFocus?: boolean}} [opts]
 */
async function route(opts = {}) {
  const { parts, params } = parseHash();
  routeToken += 1;
  const token = routeToken;
  const keepScroll = opts.cacheOnly ? window.scrollY : null;   // data refresh: stay where the user is
  for (const fn of view.cleanups) { try { fn(); } catch (err) { /* ignore */ } }
  if (!opts.cacheOnly) closeWhy();
  clearBanner('newer');
  view = newViewState();
  updateDataBanners();
  const main = document.getElementById('main');
  const name = parts[0] || 'fields';
  updateNav(name);
  const ctx = makeCtx(token, params, opts);
  try {
    if (name === 'fields') await renderFieldList(main, ctx);
    else if (name === 'field' && parts[1]) await renderFieldView(main, ctx, decodeURIComponent(parts[1]));
    else if (name === 'scout') await renderScout(main, ctx, parts[1] ? decodeURIComponent(parts[1]) : undefined);
    else if (name === 'settings') await renderSettings(main, ctx);
    else renderNotFound(main);
  } catch (err) {
    if (token === routeToken) renderLoadError(main, err);
  }
  if (token !== routeToken) return;
  const heading = main.querySelector('h1');
  document.title = heading && heading.textContent ? `${heading.textContent.trim()} – AgroDuet` : 'AgroDuet';
  if (keepScroll !== null) window.scrollTo(0, keepScroll);
  if (!opts.initial && !opts.keepFocus && heading) heading.focus();
}

function makeCtx(token, params, opts) {
  const isCurrent = () => token === routeToken;
  return {
    state,
    params,
    client: state.client,
    fetchOpts: {
      cacheOnly: Boolean(opts.cacheOnly),
      onMeta: (meta) => {
        if (!isCurrent()) return;
        view.dataUrls.add(meta.url);
        view.metas.push(meta);
        updateDataBanners();
        const update = recentUpdates.get(meta.url);
        if (meta.fromCache && update && update.fetchedAt > meta.fetchedAt) applyDataUpdate(meta.url, update);
      },
    },
    isCurrent,
    trackCard: (card) => {
      if (!isCurrent()) return;
      view.cards.push(card);
      updateDataBanners();
    },
    navigate: (hash) => {
      if (window.location.hash === hash) route();
      else window.location.hash = hash;
    },
    rerender: () => route({ keepFocus: true }),
    onCleanup: (fn) => { if (isCurrent()) view.cleanups.push(fn); else fn(); },
    openWhy: (o) => openWhy(o),
    refreshOutbox,
    flushOutbox: triggerFlush,
    registerSync: registerBackgroundSync,
    updateSettings,
    setLanguage,
    clearDataCache,
    aboutInfo,
  };
}

function updateNav(name) {
  const current = name === 'field' ? 'fields' : name;
  for (const link of document.querySelectorAll('[data-nav]')) {
    if (link.dataset.nav === current) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
}

function renderNotFound(main) {
  main.replaceChildren(h('div', { class: 'view' },
    h('h1', { tabindex: '-1' }, t('error.not_found')),
    h('p', {}, h('a', { class: 'btn', href: '#/' }, icon('arrow-left'), h('span', {}, t('field.back'))))));
}

function renderLoadError(main, err) {
  const offline = Boolean(err && (err.offline || err.status === 0));
  const apiMissing = !state.mock && err && [404, 405, 501].includes(err.status);
  main.replaceChildren(h('div', { class: 'view' },
    h('h1', { tabindex: '-1' }, t('error.title')),
    messageBox(offline ? t('error.offline') : t('error.load', { status: err && err.status !== undefined ? err.status : '?' }), {
      level: offline ? 'warn' : 'error', testid: 'load-error',
      action: { label: t('card.retry'), onClick: () => route() },
    }),
    apiMissing ? h('p', {}, h('span', {}, `${t('error.api_hint')} `), h('a', { href: '?mock=1#/' }, t('error.open_mock'))) : null));
}

/* ---------------------------------------------------------- static chrome */

function decorateStatic() {
  for (const el of document.querySelectorAll('[data-icon]')) {
    if (!el.querySelector('svg')) el.prepend(icon(el.dataset.icon));
  }
}

function translateStatic() {
  for (const el of document.querySelectorAll('[data-i18n]')) el.textContent = t(el.dataset.i18n);
  for (const el of document.querySelectorAll('[data-i18n-attr]')) {
    for (const pair of el.dataset.i18nAttr.split(';')) {
      const [attr, key] = pair.split(':').map((s) => s.trim());
      if (attr && key) el.setAttribute(attr, t(key));
    }
  }
}

function refreshMockBanner() {
  if (state.mock || state.mockServerSeen) {
    setBanner('mock', { level: 'warn', icon: 'info', text: t('banner.mock') });
    // The banner scrolls away; a fixed label keeps every scrolled view (and screenshot) marked.
    document.documentElement.classList.add('mock-mode');
    const old = document.querySelector('body > .mock-watermark');
    const label = mockLabel();
    if (old) old.replaceWith(label); else document.body.append(label);
  }
}

function setupSkipLink() {
  const link = document.querySelector('.skip-link');
  if (!link) return;
  link.addEventListener('click', (event) => {
    event.preventDefault();               // the hash is used by the router
    const main = document.getElementById('main');
    main.focus();
    main.scrollIntoView();
  });
}

function setupInteractionTracking() {
  const mark = () => { view.interacted = true; };
  document.addEventListener('pointerdown', mark, true);
  document.addEventListener('keydown', mark, true);
}

/* ------------------------------------------------- network + data freshness */

function setupNetworkStatus() {
  const update = () => {
    const online = navigator.onLine;
    const el = document.getElementById('net-status');
    if (el) {
      el.replaceChildren(icon(online ? 'online' : 'offline', { size: 18 }), h('span', {}, online ? t('status.online') : t('status.offline')));
      el.dataset.online = String(online);
    }
    updateDataBanners();
  };
  state.updateNetworkStatus = update;
  window.addEventListener('online', () => { update(); triggerFlush(); });
  window.addEventListener('offline', update);
  update();
}

/**
 * Network / saved-data age (from the service-worker headers) / stale-advice banners for this view.
 * Offline: one banner that also states when the shown data was fetched. Online: a banner only
 * when cached data older than FRESH_MS is shown while the worker revalidates it.
 */
function updateDataBanners() {
  const now = Date.now();
  const online = navigator.onLine;
  const saved = view.metas.filter((m) => m.fromCache && (!online || now - m.fetchedAt.getTime() > FRESH_MS));
  const oldest = saved.length ? new Date(Math.min(...saved.map((m) => m.fetchedAt.getTime()))) : null;
  if (!online) {
    clearBanner('freshness');
    setBanner('network', {
      level: 'warn', icon: 'offline',
      text: oldest ? t('banner.offline_with_time', { time: fmtDateTime(oldest) }) : t('banner.offline'),
    });
  } else {
    clearBanner('network');
    if (oldest) setBanner('freshness', { level: 'info', icon: 'database', text: t('banner.cached', { time: fmtDateTime(oldest) }) });
    else clearBanner('freshness');
  }
  const expired = view.cards.filter((c) => Date.parse(c.offline_valid_until) < now);
  if (expired.length) {
    const earliest = Math.min(...expired.map((c) => Date.parse(c.offline_valid_until)));
    setBanner('stale', { level: 'warn', icon: 'history', text: t('banner.stale', { time: fmtDateTime(new Date(earliest)) }) });
  } else {
    clearBanner('stale');
  }
}

/* ----------------------------------------------------------- service worker */

async function setupServiceWorker() {
  if (!('serviceWorker' in navigator)) return;
  try {
    const reg = await navigator.serviceWorker.register(new URL('../sw.js', import.meta.url).href, {
      scope: new URL('../', import.meta.url).href,
    });
    if (reg.waiting && navigator.serviceWorker.controller) showUpdateBanner(reg);
    reg.addEventListener('updatefound', () => {
      const worker = reg.installing;
      if (!worker) return;
      worker.addEventListener('statechange', () => {
        if (worker.state === 'installed' && navigator.serviceWorker.controller) showUpdateBanner(reg);
      });
    });
  } catch (err) {
    console.warn('AgroDuet: service worker registration failed', err);
  }
}

function showUpdateBanner(reg) {
  setBanner('update', {
    level: 'info', icon: 'refresh', text: t('banner.update_app'), actionLabel: t('banner.reload'),
    onAction: () => {
      reloadOnControllerChange = true;
      const worker = reg.waiting || reg.installing;
      if (worker) worker.postMessage({ type: 'SKIP_WAITING' });
    },
  });
}

function onControllerChange() {
  if (reloadOnControllerChange) { window.location.reload(); return; }
  if (!hadController) {
    // First install: data loaded before the worker took control is not cached yet; fetch it
    // again through the worker so the current view also works offline.
    hadController = true;
    for (const url of state.seenDataUrls) {
      fetch(url, { headers: { Accept: 'application/json' }, credentials: 'same-origin' }).catch(() => null);
    }
  }
}

function onServiceWorkerMessage(event) {
  const msg = event.data || {};
  if (msg.type === 'OUTBOX_CHANGED') {
    refreshOutbox();
  } else if (msg.type === 'DATA_UPDATED') {
    const update = { fetchedAt: new Date(msg.fetchedAt), changed: Boolean(msg.changed) };
    recentUpdates.set(msg.url, update);
    if (recentUpdates.size > 200) recentUpdates.delete(recentUpdates.keys().next().value);
    if (view.dataUrls.has(msg.url)) applyDataUpdate(msg.url, update);
  }
}

/**
 * Newer data for a URL of the current view was stored by the service worker: refresh the age
 * banners; if the content changed, re-render from the cache (only while the user has not started
 * interacting, so focus and reading position are not disturbed) or offer a "Show" banner.
 * @param {string} url
 * @param {{fetchedAt: Date, changed: boolean}} update
 */
function applyDataUpdate(url, update) {
  let stale = false;
  for (const m of view.metas) {
    if (m.url === url && m.fetchedAt < update.fetchedAt) {
      stale = stale || m.fromCache;
      m.fetchedAt = update.fetchedAt;
      m.fromCache = false;
    }
  }
  updateDataBanners();
  if (!update.changed || !stale) return;
  const dialog = document.getElementById('why-dialog');
  if (!view.interacted && !(dialog && dialog.open)) {
    clearTimeout(rerenderTimer);
    rerenderTimer = setTimeout(() => route({ cacheOnly: true, keepFocus: true }), 300);
  } else {
    setBanner('newer', {
      level: 'info', icon: 'refresh', text: t('banner.newer'), actionLabel: t('banner.show_newer'),
      onAction: () => { clearBanner('newer'); route({ cacheOnly: true, keepFocus: true }); },
    });
  }
}

/* ------------------------------------------------------------------ outbox */

/**
 * Update the header outbox chip and notify open views.
 * @returns {Promise<number>} pending observations
 */
async function refreshOutbox() {
  let n = 0;
  try { n = await countPending(); } catch (err) { n = 0; }
  state.outboxCount = n;
  const chip = document.getElementById('outbox-chip');
  const count = document.getElementById('outbox-count');
  if (chip && count) {
    chip.hidden = n === 0;
    count.textContent = t('outbox.badge', { n });
    chip.dataset.count = String(n);
  }
  window.dispatchEvent(new CustomEvent('agroduet:outbox', { detail: { pending: n } }));
  return n;
}

/**
 * Replay the outbox now (if online) and schedule a back-off retry while items remain.
 * @returns {Promise<{sent: number, failed: number, rejected: number, pending: number}|null>}
 */
async function triggerFlush() {
  if (!navigator.onLine) return null;
  let res = null;
  try { res = await requestFlush(); } catch (err) { res = null; }
  await refreshOutbox();
  if (state.outboxCount > 0) {
    scheduleRetry();
  } else {
    retryIndex = 0;
    clearTimeout(retryTimer);
    retryTimer = null;
  }
  return res;
}

function scheduleRetry() {
  if (retryTimer) return;
  const delay = RETRY_DELAYS_S[Math.min(retryIndex, RETRY_DELAYS_S.length - 1)] * 1000;
  retryIndex += 1;
  retryTimer = setTimeout(() => { retryTimer = null; triggerFlush(); }, delay);
}

/* ---------------------------------------------------------------- settings */

function updateSettings(patch) {
  Object.assign(state.settings, patch);
  saveSettings(state.settings);
  applyDisplaySettings(state.settings);
}

async function setLanguage(code) {
  updateSettings({ lang: code });
  await loadLanguage(code);
  setEngineCatalog(await state.client.engineCatalog(getLang()));
  translateStatic();
  state.updateNetworkStatus();
  refreshMockBanner();
  await refreshOutbox();
  await route({ keepFocus: true });
  const select = document.querySelector('[data-testid="lang-select"]');
  if (select) select.focus();
}

async function clearDataCache() {
  if ('caches' in window) {
    const names = await caches.keys();
    await Promise.all(names.filter((n) => n.startsWith('agroduet-data-')).map((n) => caches.delete(n)));
  }
  state.client._index = null;
}

async function aboutInfo() {
  let sw = t('settings.sw_unsupported');
  if ('serviceWorker' in navigator) {
    const controller = navigator.serviceWorker.controller;
    if (controller) {
      try {
        const v = await askServiceWorker(controller, { type: 'GET_VERSION' }, 2000);
        sw = t('settings.sw_active', { v: v.version });
      } catch (err) {
        sw = t('settings.sw_active', { v: '?' });
      }
    } else {
      sw = t('settings.sw_pending');
    }
  }
  return { version: APP_VERSION, sw };
}

boot().catch((err) => {
  console.error('AgroDuet failed to start', err);
  const main = document.getElementById('main');
  if (main) {
    main.replaceChildren(h('div', { class: 'view' },
      h('h1', {}, 'AgroDuet'),
      h('p', { role: 'alert' }, 'AgroDuet could not start. Please check your connection and reload.')));
  }
});
