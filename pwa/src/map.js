// SPDX-License-Identifier: Apache-2.0
/**
 * Field map. Leaflet 1.9.4 (vendored in vendor/leaflet/, BSD-2-Clause) is loaded lazily the first
 * time a map is shown and is precached by the service worker, so the vector field outline always
 * renders offline. OpenStreetMap raster tiles are only requested when the device is online and
 * the user has not switched them off in Settings (they are never cached by the service worker,
 * per the OSM tile usage policy). Without Leaflet a plain SVG outline is drawn as fallback.
 * @module map
 */
import { h } from './dom.js';

export const TILE_URL = 'https://tile.openstreetmap.org/{z}/{x}/{y}.png';
const TILE_ATTRIBUTION = '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors';

/** @type {Promise<any>|null} */
let leafletPromise = null;

/**
 * Load vendored Leaflet once (script + stylesheet).
 * @returns {Promise<any>} the global `L`
 */
export function loadLeaflet() {
  if (window.L) return Promise.resolve(window.L);
  if (!leafletPromise) {
    leafletPromise = new Promise((resolve, reject) => {
      const base = new URL('../vendor/leaflet/', import.meta.url).href;
      const css = document.createElement('link');
      css.rel = 'stylesheet';
      css.href = `${base}leaflet.css`;
      document.head.append(css);
      const script = document.createElement('script');
      script.src = `${base}leaflet.js`;
      script.onload = () => (window.L ? resolve(window.L) : reject(new Error('Leaflet missing')));
      script.onerror = () => { leafletPromise = null; reject(new Error('Leaflet failed to load')); };
      document.head.append(script);
    });
  }
  return leafletPromise;
}

/**
 * Render the field polygon (and other fields of the site as faint outlines).
 * @param {HTMLElement} container  element with a CSS height
 * @param {{geometry: object, name: string}} field
 * @param {Array<{geometry: object}>} others
 * @param {{tiles: boolean, online: boolean}} opts
 * @returns {Promise<{destroy: () => void, tiles: boolean}>}
 */
export async function renderFieldMap(container, field, others, opts) {
  let L;
  try {
    L = await loadLeaflet();
  } catch (err) {
    container.replaceChildren(svgOutline(field.geometry));
    return { destroy() {}, tiles: false };
  }
  const map = L.map(container, { scrollWheelZoom: false, zoomSnap: 0.25, attributionControl: true });
  const useTiles = Boolean(opts.tiles && opts.online);
  if (useTiles) {
    L.tileLayer(TILE_URL, { maxZoom: 19, attribution: TILE_ATTRIBUTION, crossOrigin: false }).addTo(map);
  }
  for (const other of others) {
    L.geoJSON(other.geometry, {
      interactive: false,
      style: { color: '#4b5550', weight: 1.5, dashArray: '4 4', fillOpacity: 0.04 },
    }).addTo(map);
  }
  const layer = L.geoJSON(field.geometry, {
    style: { color: '#154a2c', weight: 3, fillColor: '#2e8540', fillOpacity: 0.28 },
  }).addTo(map);
  map.fitBounds(layer.getBounds(), { padding: [40, 40], maxZoom: 16 });
  L.control.scale({ imperial: false }).addTo(map);
  return { destroy() { map.remove(); }, tiles: useTiles };
}

/**
 * Minimal SVG outline of a GeoJSON polygon (used when Leaflet cannot load).
 * @param {{type: string, coordinates: number[][][]}} geometry
 * @returns {SVGSVGElement|HTMLElement}
 */
export function svgOutline(geometry) {
  const ring = geometry && geometry.type === 'Polygon' ? geometry.coordinates[0] : null;
  if (!ring || ring.length < 3) return h('p', {}, '—');
  const lons = ring.map((p) => p[0]);
  const lats = ring.map((p) => p[1]);
  const [minX, maxX, minY, maxY] = [Math.min(...lons), Math.max(...lons), Math.min(...lats), Math.max(...lats)];
  const kx = Math.cos(((minY + maxY) / 2) * Math.PI / 180);  // equirectangular aspect correction
  const w = (maxX - minX) * kx || 1;
  const hgt = (maxY - minY) || 1;
  const scale = 90 / Math.max(w, hgt);
  const pts = ring.map(([x, y]) => `${(5 + (x - minX) * kx * scale).toFixed(2)},${(5 + (maxY - y) * scale).toFixed(2)}`).join(' ');
  const ns = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(ns, 'svg');
  svg.setAttribute('viewBox', '0 0 100 100');
  svg.setAttribute('class', 'map-fallback');
  svg.setAttribute('aria-hidden', 'true');
  const poly = document.createElementNS(ns, 'polygon');
  poly.setAttribute('points', pts);
  poly.setAttribute('fill', '#2e8540');
  poly.setAttribute('fill-opacity', '0.3');
  poly.setAttribute('stroke', '#154a2c');
  poly.setAttribute('stroke-width', '1.5');
  svg.append(poly);
  return svg;
}
