// SPDX-License-Identifier: Apache-2.0
/**
 * Status banners below the header (mock mode, offline, saved-data age, stale advice, newer data,
 * app update). The container is a polite live region; a banner's DOM node is only replaced when
 * its text changes, so screen readers do not re-announce unchanged banners.
 * @module banners
 */
import { h } from './dom.js';
import { icon } from './icons.js';

/** Display order of banner ids. */
const ORDER = ['update', 'mock', 'network', 'stale', 'freshness', 'newer'];

/**
 * @typedef {Object} BannerSpec
 * @property {'info'|'warn'|'error'} level
 * @property {string} text
 * @property {string} [icon]
 * @property {string} [actionLabel]
 * @property {() => void} [onAction]
 */

/** @type {Map<string, BannerSpec>} */
const banners = new Map();
/** @type {Map<string, {key: string, node: HTMLElement}>} */
const rendered = new Map();

/**
 * Show or update a banner.
 * @param {string} id
 * @param {BannerSpec} spec
 */
export function setBanner(id, spec) {
  banners.set(id, spec);
  render();
}

/**
 * Remove a banner.
 * @param {string} id
 */
export function clearBanner(id) {
  if (banners.delete(id)) render();
}

/** @returns {boolean} */
export function hasBanner(id) {
  return banners.has(id);
}

function render() {
  const container = document.getElementById('banners');
  if (!container) return;
  const ids = [...banners.keys()].sort((a, b) => ORDER.indexOf(a) - ORDER.indexOf(b));
  for (const id of [...rendered.keys()]) {
    if (!banners.has(id)) {
      rendered.get(id).node.remove();
      rendered.delete(id);
    }
  }
  let previous = null;
  for (const id of ids) {
    const spec = banners.get(id);
    const key = `${spec.level}|${spec.text}|${spec.actionLabel || ''}`;
    let entry = rendered.get(id);
    if (!entry || entry.key !== key) {
      const node = h('div', { class: `banner banner-${spec.level}`, 'data-testid': `banner-${id}` },
        icon(spec.icon || (spec.level === 'info' ? 'info' : 'level-moderate')),
        h('span', { class: 'banner-text' }, spec.text),
        spec.actionLabel ? h('button', { type: 'button', class: 'btn btn-small', onclick: () => spec.onAction && spec.onAction() }, spec.actionLabel) : null);
      if (entry) entry.node.replaceWith(node);
      entry = { key, node };
      rendered.set(id, entry);
    }
    if (entry.node.parentNode !== container || entry.node.previousElementSibling !== previous) {
      if (previous) previous.after(entry.node); else container.prepend(entry.node);
    }
    previous = entry.node;
  }
}
