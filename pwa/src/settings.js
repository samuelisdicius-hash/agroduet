// SPDX-License-Identifier: Apache-2.0
/**
 * User settings persisted in localStorage (per device). Economic overrides are optional: when a
 * value is null the server's (crop-specific) value from the risk card is used.
 * @module settings
 */

const STORAGE_KEY = 'agroduet.settings.v1';

/**
 * @typedef {Object} Settings
 * @property {string|null} lang          'en' | 'de' | 'lt' | 'el' (null = browser preference)
 * @property {number|null} price         grain price override, EUR per tonne
 * @property {number|null} cost          fungicide treatment cost override incl. application, EUR/ha
 * @property {boolean} largeText
 * @property {boolean} highContrast
 * @property {boolean} tiles             load OpenStreetMap background tiles when online (opt-in: off by
 *                                       default, because tile requests send the device's IP address and the
 *                                       viewed field location to tile.openstreetmap.org)
 */

/** @type {Settings} */
export const DEFAULTS = Object.freeze({
  lang: null, price: null, cost: null, largeText: false, highContrast: false, tiles: false,
});

/**
 * Read settings (defaults for anything missing or invalid).
 * @returns {Settings}
 */
export function loadSettings() {
  let stored = {};
  try {
    stored = JSON.parse(localStorage.getItem(STORAGE_KEY) || '{}') || {};
  } catch (err) {
    stored = {};
  }
  const s = { ...DEFAULTS, ...stored };
  s.price = validNumber(s.price);
  s.cost = validNumber(s.cost);
  s.largeText = Boolean(s.largeText);
  s.highContrast = Boolean(s.highContrast);
  s.tiles = s.tiles === true;   // privacy by default: only an explicit opt-in loads third-party tiles
  return s;
}

/**
 * Persist settings (silently ignored when storage is unavailable, e.g. private mode).
 * @param {Settings} settings
 */
export function saveSettings(settings) {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(settings));
  } catch (err) {
    /* storage unavailable: settings live for this session only */
  }
}

/**
 * Apply display-related settings to <html>.
 * @param {Settings} settings
 */
export function applyDisplaySettings(settings) {
  const root = document.documentElement;
  root.classList.toggle('large-text', Boolean(settings.largeText));
  root.classList.toggle('high-contrast', Boolean(settings.highContrast));
}

/**
 * @param {any} value
 * @returns {number|null} a finite, non-negative number or null
 */
export function validNumber(value) {
  if (value === null || value === undefined || value === '') return null;
  const n = Number(value);
  return Number.isFinite(n) && n >= 0 ? n : null;
}
