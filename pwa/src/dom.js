// SPDX-License-Identifier: Apache-2.0
/**
 * Minimal DOM helpers. All data is rendered through DOM APIs and textContent (never innerHTML),
 * which keeps the app XSS-safe and compatible with the strict Content-Security-Policy in index.html
 * (inline style *attributes* are blocked by CSP, so styles are set through the CSSOM only).
 * @module dom
 */

let uidCounter = 0;

/**
 * Create an HTML element.
 * @param {string} tag
 * @param {Object<string, any>} [attrs]  `class` (string|array), `text`, `dataset`, `style` (object,
 *   applied via CSSOM), `on<event>` handlers, booleans (true = present, false/null = absent)
 * @param {...any} children  nodes, strings/numbers, arrays, or null/undefined/false (skipped)
 * @returns {HTMLElement}
 */
export function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key === 'class') {
      el.className = Array.isArray(value) ? value.filter(Boolean).join(' ') : String(value);
    } else if (key === 'text') {
      el.textContent = String(value);
    } else if (key === 'dataset') {
      Object.assign(el.dataset, value);
    } else if (key === 'style' && typeof value === 'object') {
      for (const [prop, v] of Object.entries(value)) el.style.setProperty(prop, String(v));
    } else if (key.startsWith('on') && typeof value === 'function') {
      el.addEventListener(key.slice(2).toLowerCase(), value);
    } else if (value === true) {
      el.setAttribute(key, '');
    } else {
      el.setAttribute(key, String(value));
    }
  }
  append(el, children);
  return el;
}

/**
 * Append children (flattened; strings become text nodes; null/undefined/false are skipped).
 * @param {Node} parent
 * @param {Array<any>} children
 * @returns {Node} parent
 */
export function append(parent, children) {
  for (const child of [children].flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    parent.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return parent;
}

/**
 * Remove all children of an element.
 * @param {Element} el
 * @returns {Element}
 */
export function clear(el) {
  while (el.firstChild) el.removeChild(el.firstChild);
  return el;
}

/**
 * Unique id for label/aria wiring.
 * @param {string} [prefix]
 * @returns {string}
 */
export function uid(prefix = 'id') {
  uidCounter += 1;
  return `${prefix}-${uidCounter}`;
}

/**
 * Replace the content of `container` with `node`.
 * @param {Element} container
 * @param {Node} node
 */
export function swap(container, node) {
  container.replaceChildren(node);
}
