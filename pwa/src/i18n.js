// SPDX-License-Identifier: Apache-2.0
/**
 * Internationalisation: flat JSON dictionaries in i18n/{en,de,lt,el}.json, `{param}` interpolation,
 * English fallback, and a readable fallback for keys the app does not know yet (risk-card keys
 * such as `driver.*` or `limitation.*` are defined by the engine and may grow).
 * Number and date formatting uses the built-in Intl API (no external libraries).
 * @module i18n
 */

export const LANGS = ['en', 'de', 'lt', 'el'];
export const LANG_NAMES = { en: 'English', de: 'Deutsch', lt: 'Lietuvių', el: 'Ελληνικά' };

let lang = 'en';
/** @type {Object<string,string>} */
let dict = {};
/** @type {Object<string,string>} */
let fallback = {};
/** Engine label catalogue (API mode): fills keys the PWA does not define, e.g. new driver keys. */
let engine = {};
const loaded = new Map();
const own = (obj, key) => Object.prototype.hasOwnProperty.call(obj, key);

/**
 * Fetch one dictionary (cached in memory; the service worker serves it offline).
 * @param {string} code
 * @returns {Promise<Object<string,string>>}
 */
async function fetchDict(code) {
  if (loaded.has(code)) return loaded.get(code);
  const resp = await fetch(new URL(`../i18n/${code}.json`, import.meta.url));
  if (!resp.ok) throw new Error(`i18n ${code}: HTTP ${resp.status}`);
  const data = await resp.json();
  loaded.set(code, data);
  return data;
}

/**
 * Load a language (falls back to English for unknown codes) and set `<html lang>`.
 * @param {string} code
 * @returns {Promise<string>} the language actually activated
 */
export async function loadLanguage(code) {
  const target = LANGS.includes(code) ? code : 'en';
  fallback = await fetchDict('en');
  dict = target === 'en' ? fallback : await fetchDict(target).catch(() => fallback);
  lang = target;
  engine = {};
  document.documentElement.lang = target;
  return target;
}

/**
 * Install the engine's catalogue for the active language (GET /api/v1/i18n/{lang}, English
 * already merged in by the server). Lookup order: PWA (active language) -> engine -> PWA English.
 * @param {Object<string,string>} messages
 */
export function setEngineCatalog(messages) {
  engine = messages && typeof messages === 'object' ? messages : {};
}

/** @returns {string} active language code */
export function getLang() {
  return lang;
}

/**
 * Best initial language from the browser preferences.
 * @returns {string}
 */
export function detectLang() {
  const prefs = navigator.languages && navigator.languages.length ? navigator.languages : [navigator.language || 'en'];
  for (const p of prefs) {
    const base = String(p).toLowerCase().split('-')[0];
    if (LANGS.includes(base)) return base;
  }
  return 'en';
}

/**
 * Is a key defined (in the active language or English)?
 * @param {string} key
 * @returns {boolean}
 */
export function has(key) {
  return own(dict, key) || own(engine, key) || own(fallback, key);
}

/**
 * Translate a key with `{name}` parameters (an engine-style `{name:spec}` is accepted; the spec
 * is ignored because parameters arrive pre-formatted). Unknown keys are humanised, never raw.
 * @param {string} key
 * @param {Object<string, any>} [params]
 * @returns {string}
 */
export function t(key, params = {}) {
  const template = own(dict, key) ? dict[key] : own(engine, key) ? engine[key] : own(fallback, key) ? fallback[key] : undefined;
  if (template === undefined) return humanize(key);
  return String(template).replace(/\{(\w+)(?::[^{}]*)?\}/g, (m, name) => (name in params && params[name] !== null && params[name] !== undefined ? String(params[name]) : m));
}

/**
 * Readable fallback for an unknown i18n key: "driver.leaf_wetness_hours" -> "Leaf wetness hours".
 * @param {string} key
 * @returns {string}
 */
export function humanize(key) {
  const last = String(key || '').split('.').pop() || '';
  const text = last.replace(/[_-]+/g, ' ').trim();
  return text ? text.charAt(0).toUpperCase() + text.slice(1) : '';
}

/**
 * Format a number in the active locale.
 * @param {number|null|undefined} value
 * @param {number} [maxDigits]
 * @param {{signed?: boolean, minDigits?: number}} [opts]
 * @returns {string}
 */
export function fmtNum(value, maxDigits = 1, opts = {}) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return t('common.na');
  return new Intl.NumberFormat(lang, {
    maximumFractionDigits: maxDigits,
    minimumFractionDigits: opts.minDigits || 0,
    signDisplay: opts.signed ? 'exceptZero' : 'auto',
  }).format(Number(value));
}

/**
 * Format euros (no cents).
 * @param {number} value
 * @param {{signed?: boolean}} [opts]
 * @returns {string}
 */
export function fmtEur(value, opts = {}) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return t('common.na');
  return new Intl.NumberFormat(lang, {
    style: 'currency', currency: 'EUR', maximumFractionDigits: 0, minimumFractionDigits: 0,
    signDisplay: opts.signed ? 'exceptZero' : 'auto',
  }).format(Number(value));
}

/**
 * Parse "YYYY-MM-DD" as a local calendar date (no timezone shift).
 * @param {string} iso
 * @returns {Date}
 */
export function parseIsoDate(iso) {
  const [y, m, d] = String(iso).slice(0, 10).split('-').map(Number);
  return new Date(y, m - 1, d);
}

/**
 * Format a calendar date ("YYYY-MM-DD") in the active locale.
 * @param {string} iso
 * @returns {string}
 */
export function fmtDate(iso) {
  if (!iso) return t('common.na');
  return new Intl.DateTimeFormat(lang, { day: 'numeric', month: 'short', year: 'numeric' }).format(parseIsoDate(iso));
}

/**
 * Format a timestamp (ISO string or Date) in the active locale and the device time zone.
 * @param {string|Date} value
 * @returns {string}
 */
export function fmtDateTime(value) {
  if (!value) return t('common.na');
  const d = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(d.getTime())) return String(value);
  return new Intl.DateTimeFormat(lang, { day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' }).format(d);
}

/** Zadoks principal growth stage (first digit) -> i18n key. */
const PRINCIPAL_STAGE_KEYS = [
  'gs.germination', 'gs.seedling', 'gs.tillering', 'gs.stem_elongation', 'gs.booting',
  'gs.heading', 'gs.flowering', 'gs.milk_development', 'gs.dough_development', 'gs.ripening',
];

/**
 * Label of a GrowthStage: its `label_key` if this app knows it, otherwise derived from Zadoks.
 * @param {{zadoks: number, label_key: string}} gs
 * @returns {string}
 */
export function stageLabel(gs) {
  if (gs.label_key && has(gs.label_key)) return t(gs.label_key);
  const idx = Math.min(9, Math.max(0, Math.floor(Number(gs.zadoks) / 10)));
  return t(PRINCIPAL_STAGE_KEYS[idx]);
}

/**
 * Format template parameters of an Explanation for display.
 * Known id-valued params are translated; numbers and ISO dates are localised.
 * @param {Object<string, any>} params
 * @returns {Object<string, string>}
 */
export function formatParams(params = {}) {
  const out = {};
  for (const [key, value] of Object.entries(params || {})) {
    if (value === null || value === undefined) continue;
    if (key === 'disease' || key === 'target_disease') out[key] = t(`disease.${value}`);
    else if (key === 'crop') out[key] = t(`crop.${value}`);
    else if (key === 'decision') out[key] = t(`decision.${value}`);
    else if (key === 'cdi_class') out[key] = t(`drought.class.${value}`);
    else if (typeof value === 'number' && /eur|benefit|cost|loss_eur/.test(key)) out[key] = fmtEur(value, { signed: /net|benefit/.test(key) });
    else if (typeof value === 'number') out[key] = fmtNum(value, Math.abs(value) < 10 ? 1 : 0);
    else if (typeof value === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(value)) out[key] = fmtDate(value);
    else out[key] = String(value);
  }
  return out;
}

/**
 * Text of an Explanation. When the server rendered `text` in the requested language it is used;
 * otherwise (mock mode, other language) the local template for `summary_key` is rendered.
 * @param {{summary_key: string, params?: object, text?: string|null}} expl
 * @param {boolean} preferServerText
 * @returns {string}
 */
export function explanationText(expl, preferServerText) {
  if (preferServerText && expl.text) return expl.text;
  if (has(expl.summary_key)) return t(expl.summary_key, formatParams(expl.params));
  return expl.text || humanize(expl.summary_key);
}
