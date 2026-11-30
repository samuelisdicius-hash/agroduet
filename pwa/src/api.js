// SPDX-License-Identifier: Apache-2.0
/**
 * Data access for the PWA. Two interchangeable backends with the same response shapes
 * (docs/CONTRACT.md, agroduet/models.py):
 *   - API mode (default): same-origin REST API under /api/v1 (FastAPI serves the PWA from ../pwa).
 *   - Mock mode (?mock=1): static JSON in pwa/mock/ for UI development without the API.
 * All requests go through fetch(), so the service worker caches both (stale-while-revalidate)
 * and reports cache state in the `X-AgroDuet-Cache` / `X-AgroDuet-Fetched-At` response headers.
 * @module api
 */

/** Name of the service worker's data cache (keep in sync with DATA_CACHE in sw.js). */
export const DATA_CACHE_NAME = 'agroduet-data-v1';

/** Error with HTTP status (0 = network failure) and an `offline` flag. */
export class HttpError extends Error {
  /**
   * @param {number} status
   * @param {string} message
   * @param {{offline?: boolean, url?: string}} [opts]
   */
  constructor(status, message, opts = {}) {
    super(message);
    this.name = 'HttpError';
    this.status = status;
    this.offline = Boolean(opts.offline);
    this.url = opts.url || '';
  }
}

/**
 * Today's local calendar date as YYYY-MM-DD.
 * @returns {string}
 */
export function todayIso() {
  const d = new Date();
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

/**
 * @typedef {Object} FetchMeta
 * @property {string} url          absolute request URL (service-worker cache key)
 * @property {boolean} fromCache   served from the service-worker cache
 * @property {Date} fetchedAt      when the data was fetched from the network
 * @property {boolean} mockServer  the server marked the data as mock (dev server)
 */

/**
 * Field id of a GeoJSON feature from /fields (properties.id, or feature.id).
 * @param {{id?: string, properties?: {id?: string}}} feature
 * @returns {string}
 */
export function fieldIdOf(feature) {
  return (feature.properties && feature.properties.id) || feature.id;
}

export class DataClient {
  /**
   * @param {{mock: boolean, apiBase: string, onFetch?: (meta: FetchMeta) => void,
   *          riskCardParams?: () => Object<string, number>}} opts
   *   riskCardParams: extra risk-card query parameters (the user's price/cost overrides)
   */
  constructor({ mock, apiBase, onFetch, riskCardParams }) {
    this.mock = Boolean(mock);
    this.apiBase = String(apiBase || '/api/v1').replace(/\/$/, '');
    this.mockBase = new URL('../mock/', import.meta.url).href;
    this.onFetch = onFetch || (() => {});
    this.riskCardParams = riskCardParams || (() => ({}));
    /** @type {Promise<any>|null} */
    this._index = null;
  }

  /** The API renders Explanation.text in the requested language; mock files only in English. */
  get rendersText() {
    return !this.mock;
  }

  /** Absolute URL of the observations endpoint (used by the outbox). */
  get observationsUrl() {
    return new URL(`${this.apiBase}/observations`, window.location.href).href;
  }

  /**
   * Mock index (available risk-card dates per field).
   * @param {{cacheOnly?: boolean}} [opts]
   * @returns {Promise<{default_date: string, riskcards: Object<string, string[]>}|null>}
   */
  async index(opts = {}) {
    if (!this.mock) return null;
    if (!this._index) {
      this._index = this.getJson(`${this.mockBase}index.json`, opts).then((r) => r.data);
      this._index.catch(() => { this._index = null; });
    }
    return this._index;
  }

  /**
   * Default date: today (API) or the newest demo date (mock).
   * @returns {Promise<string>}
   */
  async defaultDate() {
    if (!this.mock) return todayIso();
    const idx = await this.index();
    return idx.default_date;
  }

  /**
   * Dates with a mock risk card for a field (null in API mode = any date may be requested).
   * @param {string} [fieldId]  omitted = union over all fields
   * @returns {Promise<string[]|null>}
   */
  async availableDates(fieldId) {
    if (!this.mock) return null;
    const idx = await this.index();
    if (fieldId) return [...(idx.riskcards[fieldId] || [])].sort();
    return [...new Set(Object.values(idx.riskcards).flat())].sort();
  }

  /**
   * GeoJSON FeatureCollection of fields.
   * @param {{cacheOnly?: boolean}} [opts]
   * @returns {Promise<{data: any, meta: FetchMeta}>}
   */
  getFields(opts = {}) {
    return this.getJson(this.mock ? `${this.mockBase}fields.json` : `${this.apiBase}/fields`, opts);
  }

  /**
   * List of sites.
   * @param {{cacheOnly?: boolean}} [opts]
   * @returns {Promise<{data: any[], meta: FetchMeta}>}
   */
  getSites(opts = {}) {
    return this.getJson(this.mock ? `${this.mockBase}sites.json` : `${this.apiBase}/sites`, opts);
  }

  /**
   * URL of a risk card.
   * @param {string} fieldId
   * @param {string|null} date  YYYY-MM-DD; null = the live card (API mode: no `date`, so the server
   *   uses the field site's own "today" and the URL - the offline cache key - stays the same every day)
   * @param {string} lang
   * @returns {string}
   */
  riskCardUrl(fieldId, date, lang) {
    const id = encodeURIComponent(fieldId);
    if (this.mock) return `${this.mockBase}riskcards/${id}_${date}.json`;
    const query = new URLSearchParams(date ? { date, lang } : { lang });
    for (const [key, value] of Object.entries(this.riskCardParams())) query.set(key, String(value));
    return `${this.apiBase}/fields/${id}/riskcard?${query.toString()}`;
  }

  /**
   * Engine label catalogue (GET /api/v1/i18n/{lang}: driver, limitation, growth-stage labels ...).
   * API mode only; resolves to {} when unavailable (older API, offline without a saved copy).
   * @param {string} lang
   * @returns {Promise<Object<string,string>>}
   */
  async engineCatalog(lang) {
    if (this.mock) return {};
    try {
      const { data } = await this.getJson(`${this.apiBase}/i18n/${encodeURIComponent(lang)}`);
      return (data && data.messages) || {};
    } catch (err) {
      return {};
    }
  }

  /**
   * RiskCard for a field and date. Throws HttpError(404) when no card exists.
   * @param {string} fieldId
   * @param {string} date
   * @param {string} lang
   * @param {{cacheOnly?: boolean}} [opts]
   * @returns {Promise<{data: any, meta: FetchMeta}>}
   */
  async getRiskCard(fieldId, date, lang, opts = {}) {
    if (this.mock) {
      const dates = await this.availableDates(fieldId);
      if (!dates.includes(date)) throw new HttpError(404, `no mock risk card for ${fieldId} on ${date}`);
    }
    return this.getJson(this.riskCardUrl(fieldId, date, lang), opts);
  }

  /**
   * Live risk card; when it cannot be loaded because the device is offline and no copy of it is
   * saved, the newest risk card of the field that IS saved on this device (resolves `fallback: true`).
   * @param {string} fieldId
   * @param {string} date   the date shown in the UI (mock mode needs it; the API request omits it)
   * @param {string} lang
   * @param {{cacheOnly?: boolean, onMeta?: Function}} [opts]
   * @returns {Promise<{data: any, meta: FetchMeta, fallback: boolean}>}
   */
  async getLiveRiskCard(fieldId, date, lang, opts = {}) {
    try {
      const res = await this.getRiskCard(fieldId, this.mock ? date : null, lang, opts);
      return { ...res, fallback: false };
    } catch (err) {
      if (!(err && (err.offline || err.status === 0))) throw err;
      const saved = await this.newestSavedRiskCard(fieldId, lang);
      if (!saved) throw err;
      this.onFetch(saved.meta);
      if (typeof opts.onMeta === 'function') opts.onMeta(saved.meta);
      return { ...saved, fallback: true };
    }
  }

  /**
   * Newest risk card of a field in the service worker's data cache (any date; the same language
   * preferred), or null. Used when the live card is not available offline (e.g. the next morning).
   * @param {string} fieldId
   * @param {string} lang
   * @returns {Promise<{data: any, meta: FetchMeta}|null>}
   */
  async newestSavedRiskCard(fieldId, lang) {
    if (typeof caches === 'undefined') return null;
    let cache;
    try {
      cache = await caches.open(DATA_CACHE_NAME);
    } catch (err) {
      return null;
    }
    const id = encodeURIComponent(fieldId);
    const apiPath = new URL(`${this.apiBase}/fields/${id}/riskcard`, window.location.href).pathname;
    const mockPrefix = new URL(`riskcards/${id}_`, this.mockBase).pathname;
    const found = [];
    for (const req of await cache.keys()) {
      const url = new URL(req.url);
      const isApi = !this.mock && url.pathname === apiPath;
      const isMock = this.mock && url.pathname.startsWith(mockPrefix);
      if (!isApi && !isMock) continue;
      const resp = await cache.match(req, { ignoreVary: true });
      if (!resp) continue;
      let data;
      try { data = await resp.json(); } catch (err) { continue; }
      if (!data || data.field_id !== fieldId || !data.date) continue;
      const fetched = resp.headers.get('X-AgroDuet-Fetched-At');
      found.push({
        data,
        sameLang: !isApi || (url.searchParams.get('lang') || '') === lang,
        meta: {
          url: url.href, fromCache: true, fetchedAt: fetched ? new Date(fetched) : new Date(0),
          mockServer: resp.headers.get('X-AgroDuet-Data') === 'mock',
        },
      });
    }
    if (!found.length) return null;
    found.sort((a, b) => (Number(b.sameLang) - Number(a.sameLang))
      || String(b.data.date).localeCompare(String(a.data.date))
      || (b.meta.fetchedAt.getTime() - a.meta.fetchedAt.getTime()));
    return { data: found[0].data, meta: found[0].meta };
  }

  /**
   * GET JSON and collect cache metadata from the service-worker headers.
   * @param {string} url
   * @param {{cacheOnly?: boolean, onMeta?: (meta: FetchMeta) => void}} [opts]
   *   cacheOnly: answer from the service-worker cache without revalidation;
   *   onMeta: called with the cache metadata of this response (per-view freshness tracking)
   * @returns {Promise<{data: any, meta: FetchMeta}>}
   */
  async getJson(url, opts = {}) {
    const absolute = new URL(url, window.location.href).href;
    const headers = { Accept: 'application/json' };
    if (opts.cacheOnly) headers['X-AgroDuet-Cache-Only'] = '1';
    let resp;
    try {
      resp = await fetch(absolute, { headers, credentials: 'same-origin' });
    } catch (err) {
      throw new HttpError(0, 'network error', { offline: true, url: absolute });
    }
    const cacheState = resp.headers.get('X-AgroDuet-Cache');
    if (!resp.ok) {
      let detail = null;
      try { detail = await resp.json(); } catch (err) { detail = null; }
      const message = detail && detail.detail ? String(detail.detail) : resp.statusText;
      throw new HttpError(resp.status, message, { offline: cacheState === 'offline' || Boolean(detail && detail.offline), url: absolute });
    }
    const data = await resp.json();
    const fetchedAtHeader = resp.headers.get('X-AgroDuet-Fetched-At');
    const meta = {
      url: absolute,
      fromCache: cacheState === 'hit',
      fetchedAt: fetchedAtHeader ? new Date(fetchedAtHeader) : new Date(),
      mockServer: resp.headers.get('X-AgroDuet-Data') === 'mock',
    };
    this.onFetch(meta);
    if (typeof opts.onMeta === 'function') opts.onMeta(meta);
    return { data, meta };
  }
}
