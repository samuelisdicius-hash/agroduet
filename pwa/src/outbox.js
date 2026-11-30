// SPDX-License-Identifier: Apache-2.0
/**
 * Page-side outbox API for scouting observations (agroduet/models.py `Observation`).
 * Observations are always written to IndexedDB first (works offline), then sent:
 *   - immediately when online,
 *   - on the window 'online' event, by asking the service worker to replay the outbox,
 *   - by Background Sync (Chromium) even when the app is closed,
 *   - by a back-off timer while items remain pending.
 * If no service worker controls the page the page flushes the outbox itself.
 * @module outbox
 */
import './outbox-core.js';

/** @type {any} */
const core = globalThis.AgroDuetOutbox;
export const SYNC_TAG = 'agroduet-outbox';

/**
 * RFC 4122 version-4 UUID (crypto.randomUUID needs a secure context; getRandomValues does not).
 * @returns {string}
 */
export function newClientId() {
  if (globalThis.crypto && typeof crypto.randomUUID === 'function') return crypto.randomUUID();
  const b = crypto.getRandomValues(new Uint8Array(16));
  b[6] = (b[6] & 0x0f) | 0x40;
  b[8] = (b[8] & 0x3f) | 0x80;
  const hex = [...b].map((x) => x.toString(16).padStart(2, '0')).join('');
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

/**
 * Store an observation in the outbox.
 * @param {object} observation  Observation body (client_id is the idempotency key)
 * @param {string} endpoint     absolute URL of POST /api/v1/observations
 * @returns {Promise<object>} the stored outbox item
 */
export async function queueObservation(observation, endpoint) {
  const item = {
    client_id: observation.client_id,
    body: observation,
    endpoint,
    status: 'pending',
    attempts: 0,
    queued_at: new Date().toISOString(),
    last_error: null,
  };
  await core.put(item);
  return item;
}

/** @returns {Promise<object[]>} outbox items, oldest first */
export function listOutbox() {
  return core.all();
}

/** @returns {Promise<number>} number of observations still to be sent */
export function countPending() {
  return core.pendingCount();
}

/**
 * Delete an item (user action).
 * @param {string} clientId
 * @returns {Promise<void>}
 */
export function deleteItem(clientId) {
  return core.remove(clientId);
}

/**
 * Ask the service worker to replay the outbox (it owns the replay); fall back to flushing in
 * the page when no worker controls it or the worker does not answer.
 * @returns {Promise<{sent: number, failed: number, rejected: number, pending: number}>}
 */
export async function requestFlush() {
  const sw = navigator.serviceWorker && navigator.serviceWorker.controller;
  if (sw) {
    try {
      const res = await askServiceWorker(sw, { type: 'FLUSH_OUTBOX' }, 20000);
      if (res && !res.error) return res;
    } catch (err) {
      /* fall through to a page-side flush */
    }
  }
  return core.flush();
}

/**
 * Register a Background Sync so the browser replays the outbox when connectivity returns
 * (Chromium only; silently ignored elsewhere).
 * @returns {Promise<boolean>} true when registered
 */
export async function registerBackgroundSync() {
  try {
    if (!('serviceWorker' in navigator)) return false;
    const reg = await navigator.serviceWorker.ready;
    if (!reg.sync) return false;
    await reg.sync.register(SYNC_TAG);
    return true;
  } catch (err) {
    return false;
  }
}

/**
 * Send a message to the service worker and wait for the reply on a MessageChannel.
 * @param {ServiceWorker} sw
 * @param {object} message
 * @param {number} timeoutMs
 * @returns {Promise<any>}
 */
export function askServiceWorker(sw, message, timeoutMs) {
  return new Promise((resolve, reject) => {
    const channel = new MessageChannel();
    const timer = setTimeout(() => reject(new Error('service worker timeout')), timeoutMs);
    channel.port1.onmessage = (event) => {
      clearTimeout(timer);
      resolve(event.data);
    };
    sw.postMessage(message, [channel.port2]);
  });
}
