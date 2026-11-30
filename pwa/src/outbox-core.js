// SPDX-License-Identifier: Apache-2.0
/*
 * AgroDuet outbox core: a small IndexedDB queue for scouting observations that were captured
 * (possibly offline) on the device and still have to be POSTed to /api/v1/observations.
 *
 * Shared by two execution contexts, so it must stay a plain script without import/export:
 *   - the page imports it for its side effect (`import './outbox-core.js'`), and
 *   - the service worker loads it with `importScripts('src/outbox-core.js')`.
 * It attaches `AgroDuetOutbox` to the global object.
 *
 * Delivery semantics: at-least-once. Every item carries the device-generated `client_id`, which
 * the API uses as idempotency key, so a duplicate POST (page and service worker flushing at the
 * same time, or a lost response) is harmless.
 */
(function (global) {
  'use strict';

  var DB_NAME = 'agroduet';
  var DB_VERSION = 1;
  var STORE = 'outbox';
  /** HTTP statuses that are worth retrying although they are 4xx. */
  var RETRYABLE_4XX = [408, 425, 429];
  /** Per-context lock so that one context never runs two flushes concurrently. */
  var flushing = null;

  /**
   * Open (and if needed create/upgrade) the AgroDuet IndexedDB database.
   * @returns {Promise<IDBDatabase>}
   */
  function openDb() {
    return new Promise(function (resolve, reject) {
      var req = global.indexedDB.open(DB_NAME, DB_VERSION);
      req.onupgradeneeded = function () {
        var db = req.result;
        if (!db.objectStoreNames.contains(STORE)) {
          db.createObjectStore(STORE, { keyPath: 'client_id' });
        }
      };
      req.onsuccess = function () { resolve(req.result); };
      req.onerror = function () { reject(req.error); };
      req.onblocked = function () { reject(new Error('IndexedDB open blocked')); };
    });
  }

  /**
   * Run one operation in a transaction on the outbox store.
   * @param {IDBTransactionMode} mode
   * @param {(store: IDBObjectStore) => (IDBRequest|null)} op  issues requests synchronously
   * @returns {Promise<any>} result of the returned request (if any) once the transaction completed
   */
  function withStore(mode, op) {
    return openDb().then(function (db) {
      return new Promise(function (resolve, reject) {
        var tx = db.transaction(STORE, mode);
        var value;
        var req = op(tx.objectStore(STORE));
        if (req) { req.onsuccess = function () { value = req.result; }; }
        tx.oncomplete = function () { db.close(); resolve(value); };
        tx.onerror = function () { db.close(); reject(tx.error); };
        tx.onabort = function () { db.close(); reject(tx.error || new Error('transaction aborted')); };
      });
    });
  }

  /** @returns {string} current time as ISO 8601 UTC string */
  function nowIso() { return new Date().toISOString(); }

  var api = {
    /**
     * Insert or replace an outbox item.
     * @param {{client_id: string, body: object, endpoint: string, status: string,
     *          attempts: number, queued_at: string, last_error: (string|null)}} item
     * @returns {Promise<void>}
     */
    put: function (item) { return withStore('readwrite', function (st) { return st.put(item); }); },

    /**
     * Merge `changes` into an item only if it still exists (atomic get+put in one transaction),
     * so a concurrent successful send in another context is never "resurrected".
     * @param {string} clientId
     * @param {object} changes
     * @returns {Promise<void>}
     */
    patch: function (clientId, changes) {
      return withStore('readwrite', function (st) {
        var g = st.get(clientId);
        g.onsuccess = function () {
          if (g.result) {
            var updated = Object.assign({}, g.result, changes);
            st.put(updated);
          }
        };
        return null;
      });
    },

    /**
     * All items, oldest first.
     * @returns {Promise<Array<object>>}
     */
    all: function () {
      return withStore('readonly', function (st) { return st.getAll(); }).then(function (items) {
        return (items || []).sort(function (a, b) { return String(a.queued_at).localeCompare(String(b.queued_at)); });
      });
    },

    /**
     * Remove one item.
     * @param {string} clientId
     * @returns {Promise<void>}
     */
    remove: function (clientId) { return withStore('readwrite', function (st) { return st.delete(clientId); }); },

    /**
     * Number of items that are still to be sent (rejected items are excluded).
     * @returns {Promise<number>}
     */
    pendingCount: function () {
      return api.all().then(function (items) {
        return items.filter(function (i) { return i.status !== 'rejected'; }).length;
      });
    },

    /**
     * POST every pending item to its endpoint (oldest first). Successful items are removed,
     * permanent client errors (4xx except 408/425/429) are marked "rejected" and kept for the
     * user to inspect, network errors stop the run (the network is down; retry later).
     * @param {{fetch?: typeof fetch}} [opts]
     * @returns {Promise<{sent: number, failed: number, rejected: number, pending: number}>}
     */
    flush: function (opts) {
      if (flushing) { return flushing; }
      var doFetch = (opts && opts.fetch) || function (url, init) { return global.fetch(url, init); };
      var result = { sent: 0, failed: 0, rejected: 0, pending: 0 };
      flushing = api.all().then(function (items) {
        var queue = items.filter(function (i) { return i.status !== 'rejected'; });
        var stop = false;
        return queue.reduce(function (chain, item) {
          return chain.then(function () {
            if (stop) { return null; }
            var attempt = { attempts: (item.attempts || 0) + 1, last_attempt_at: nowIso() };
            return doFetch(item.endpoint, {
              method: 'POST',
              headers: { 'Content-Type': 'application/json', 'Idempotency-Key': item.client_id },
              body: JSON.stringify(item.body),
              cache: 'no-store',
              credentials: 'same-origin'
            }).then(function (resp) {
              if (resp.ok) {
                result.sent += 1;
                return api.remove(item.client_id);
              }
              var permanent = resp.status >= 400 && resp.status < 500 && RETRYABLE_4XX.indexOf(resp.status) < 0;
              if (permanent) {
                result.rejected += 1;
                return api.patch(item.client_id, Object.assign(attempt, { status: 'rejected', last_error: 'HTTP ' + resp.status }));
              }
              result.failed += 1;
              return api.patch(item.client_id, Object.assign(attempt, { status: 'pending', last_error: 'HTTP ' + resp.status }));
            }, function (err) {
              result.failed += 1;
              stop = true;  // network unreachable: do not hammer the remaining items
              return api.patch(item.client_id, Object.assign(attempt, { status: 'pending', last_error: 'network: ' + (err && err.message ? err.message : String(err)) }));
            });
          });
        }, Promise.resolve());
      }).then(function () {
        return api.pendingCount();
      }).then(function (pending) {
        result.pending = pending;
        return result;
      });
      return flushing.then(function (r) { flushing = null; return r; }, function (e) { flushing = null; throw e; });
    }
  };

  global.AgroDuetOutbox = api;
})(typeof self !== 'undefined' ? self : globalThis);
