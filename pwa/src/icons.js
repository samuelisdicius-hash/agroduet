// SPDX-License-Identifier: Apache-2.0
/**
 * Small inline SVG icon set (own drawings, 24x24, stroke = currentColor).
 * Icons are decorative (aria-hidden); every icon is always accompanied by visible text, so
 * meaning is never conveyed by colour or shape alone.
 * @module icons
 */

const SVG_NS = 'http://www.w3.org/2000/svg';

/** Shape definitions: [elementName, attributes]. */
const SHAPES = {
  'level-low': [['circle', { cx: 12, cy: 12, r: 9 }], ['path', { d: 'M8 12.5l2.7 2.7L16.5 9.5' }]],
  'level-moderate': [['path', { d: 'M12 3.2L21.8 20H2.2Z' }], ['path', { d: 'M12 9.5v4.5' }], ['path', { d: 'M12 17.2v.1' }]],
  'level-high': [['path', { d: 'M7.6 2.5h8.8l5.1 5.1v8.8l-5.1 5.1H7.6l-5.1-5.1V7.6Z' }], ['path', { d: 'M12 7v6.2' }], ['path', { d: 'M12 16.6v.1' }]],
  'level-none': [['circle', { cx: 12, cy: 12, r: 9 }], ['path', { d: 'M8 12h8' }]],
  drought: [['path', { d: 'M12 3c3.6 4.3 6 7.5 6 10.6a6 6 0 0 1-12 0C6 10.5 8.4 7.3 12 3Z' }], ['path', { d: 'M4 4l16 16' }]],
  droplet: [['path', { d: 'M12 3c3.6 4.3 6 7.5 6 10.6a6 6 0 0 1-12 0C6 10.5 8.4 7.3 12 3Z' }]],
  'outlook-improving': [['path', { d: 'M4 17l6-6 4 3 6-7' }], ['path', { d: 'M15 7h5v5' }]],
  'outlook-stable': [['path', { d: 'M4 12h15' }], ['path', { d: 'M15 8l4 4-4 4' }]],
  'outlook-worsening': [['path', { d: 'M4 7l6 6 4-3 6 7' }], ['path', { d: 'M15 17h5v-5' }]],
  fungicide: [['path', { d: 'M12 3l7 3v5.5c0 4.3-2.9 7.9-7 9.5-4.1-1.6-7-5.2-7-9.5V6Z' }], ['path', { d: 'M12 9v6M9 12h6' }]],
  no_fungicide: [['path', { d: 'M12 3l7 3v5.5c0 4.3-2.9 7.9-7 9.5-4.1-1.6-7-5.2-7-9.5V6Z' }], ['path', { d: 'M4 4l16 16' }]],
  irrigation: [['path', { d: 'M12 3c3.6 4.3 6 7.5 6 10.6a6 6 0 0 1-12 0C6 10.5 8.4 7.3 12 3Z' }], ['path', { d: 'M9.5 14.5a2.6 2.6 0 0 0 2.5 2.3' }]],
  nitrogen_timing: [['circle', { cx: 12, cy: 12, r: 9 }], ['path', { d: 'M9 16V8l6 8V8' }]],
  scouting: [['circle', { cx: 10.5, cy: 10.5, r: 6 }], ['path', { d: 'M15 15l5.5 5.5' }]],
  no_action: [['path', { d: 'M5 12.5l4.5 4.5L19 7.5' }]],
  check: [['path', { d: 'M5 12.5l4.5 4.5L19 7.5' }]],
  info: [['circle', { cx: 12, cy: 12, r: 9 }], ['path', { d: 'M12 11v5.5' }], ['path', { d: 'M12 7.6v.1' }]],
  history: [['path', { d: 'M4 12a8 8 0 1 0 2.4-5.7' }], ['path', { d: 'M4 3.5v4.5h4.5' }], ['path', { d: 'M12 8v4.3l3 1.8' }]],
  offline: [['path', { d: 'M7 18.5h10a4 4 0 0 0 .7-7.9 6 6 0 0 0-11.3-1.3A4.6 4.6 0 0 0 7 18.5Z' }], ['path', { d: 'M3 3l18 18' }]],
  online: [['path', { d: 'M7 18.5h10a4 4 0 0 0 .7-7.9 6 6 0 0 0-11.3-1.3A4.6 4.6 0 0 0 7 18.5Z' }], ['path', { d: 'M9.3 13.8l2 2 3.6-3.6' }]],
  pin: [['path', { d: 'M12 21s-6.5-5.8-6.5-11.2a6.5 6.5 0 0 1 13 0C18.5 15.2 12 21 12 21Z' }], ['circle', { cx: 12, cy: 9.8, r: 2.3 }]],
  leaf: [['path', { d: 'M5 19c0-8.3 5.2-14 14.5-14.5C19.4 13.9 13.6 19 5 19Z' }], ['path', { d: 'M5 19l8-8' }]],
  sliders: [['path', { d: 'M4 7h9M17 7h3M4 12h3M11 12h9M4 17h11M19 17h1' }], ['circle', { cx: 15, cy: 7, r: 2 }], ['circle', { cx: 9, cy: 12, r: 2 }], ['circle', { cx: 17, cy: 17, r: 2 }]],
  list: [['path', { d: 'M9 6h11M9 12h11M9 18h11' }], ['path', { d: 'M4.5 6h.1M4.5 12h.1M4.5 18h.1' }]],
  refresh: [['path', { d: 'M19.5 11a7.6 7.6 0 1 0-2.2 5.6' }], ['path', { d: 'M20 4.5V11h-6.5' }]],
  close: [['path', { d: 'M6 6l12 12M18 6L6 18' }]],
  calendar: [['rect', { x: 3.5, y: 5, width: 17, height: 15.5, rx: 2 }], ['path', { d: 'M3.5 10h17M8 3v4M16 3v4' }]],
  database: [['ellipse', { cx: 12, cy: 6, rx: 7, ry: 3 }], ['path', { d: 'M5 6v12c0 1.7 3.1 3 7 3s7-1.3 7-3V6' }], ['path', { d: 'M5 12c0 1.7 3.1 3 7 3s7-1.3 7-3' }]],
  send: [['path', { d: 'M3.5 11.5L20.5 4l-7 16.5-2.3-6.8Z' }], ['path', { d: 'M11.2 13.7L20.5 4' }]],
  trash: [['path', { d: 'M4.5 7h15M10 7V4.5h4V7M6.8 7l1 13h8.4l1-13' }]],
  euro: [['path', { d: 'M17.5 6.6A6.6 6.6 0 1 0 17.5 17.4' }], ['path', { d: 'M4.5 10.3h8.5M4.5 13.7h8.5' }]],
  'arrow-left': [['path', { d: 'M19 12H5M11 6l-6 6 6 6' }]],
  map: [['path', { d: 'M3.5 6.5l5.5-2.5 6 2.5 5.5-2.5v13.5l-5.5 2.5-6-2.5-5.5 2.5Z' }], ['path', { d: 'M9 4v13.5M15 6.5V20' }]],
  plus: [['path', { d: 'M12 5v14M5 12h14' }]],
};

/**
 * Create an inline SVG icon.
 * @param {string} name  key of SHAPES (unknown names fall back to "info")
 * @param {{size?: number, className?: string}} [opts]
 * @returns {SVGSVGElement}
 */
export function icon(name, opts = {}) {
  const size = opts.size || 20;
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('width', String(size));
  svg.setAttribute('height', String(size));
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '2');
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  svg.setAttribute('aria-hidden', 'true');
  svg.setAttribute('focusable', 'false');
  svg.setAttribute('class', `icon icon-${name}${opts.className ? ` ${opts.className}` : ''}`);
  for (const [tag, attrs] of SHAPES[name] || SHAPES.info) {
    const el = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
    svg.append(el);
  }
  return svg;
}

/** @returns {string[]} available icon names (used by tests) */
export function iconNames() {
  return Object.keys(SHAPES);
}
