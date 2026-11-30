// SPDX-License-Identifier: Apache-2.0
/**
 * Shared UI components. Every status is shown as icon + text (+ colour), never colour alone.
 * @module views/common
 */
import { h, uid } from '../dom.js';
import { icon } from '../icons.js';
import { t, fmtDate, has, humanize } from '../i18n.js';
import { todayIso } from '../api.js';

const LEVEL_ICON = { low: 'level-low', moderate: 'level-moderate', high: 'level-high', none: 'level-none' };

/**
 * Risk level badge (traffic light).
 * @param {'low'|'moderate'|'high'|'none'|null} level  null = loading
 * @param {{overall?: boolean, testid?: string}} [opts]
 * @returns {HTMLElement}
 */
export function levelBadge(level, opts = {}) {
  if (level === null) {
    return h('span', { class: 'badge lvl-none', 'aria-busy': 'true' }, icon('refresh'), t('common.loading'));
  }
  const key = opts.overall ? `overall.${level}` : `level.${level}`;
  return h('span', { class: `badge lvl-${level}`, 'data-testid': opts.testid, 'data-level': level },
    icon(LEVEL_ICON[level] || 'level-none'), h('span', {}, t(key)));
}

/** Drought class -> traffic-light-like icon. */
const DROUGHT_ICON = {
  normal: 'level-low', watch: 'info', warning: 'level-moderate', alert: 'level-high',
  partial_recovery: 'outlook-improving', recovery: 'outlook-improving',
};

/**
 * Drought class badge (EDO CDI classes + normal).
 * @param {string} cdiClass
 * @param {{prefix?: boolean, testid?: string}} [opts]
 * @returns {HTMLElement}
 */
export function droughtBadge(cdiClass, opts = {}) {
  return h('span', { class: `badge dc-${cdiClass}`, 'data-testid': opts.testid, 'data-class': cdiClass },
    icon(DROUGHT_ICON[cdiClass] || 'drought'),
    h('span', {}, opts.prefix ? t('drought.badge', { cls: t(`drought.class.${cdiClass}`) }) : t(`drought.class.${cdiClass}`)));
}

/**
 * 7-day drought outlook chip.
 * @param {'improving'|'stable'|'worsening'} outlook
 * @returns {HTMLElement}
 */
export function outlookChip(outlook) {
  return h('span', { class: `chip outlook outlook-${outlook}`, 'data-testid': 'drought-outlook' },
    icon(`outlook-${outlook}`), h('span', {}, `${t('drought.outlook')}: ${t(`outlook.${outlook}`)}`));
}

/**
 * Provenance chip for a SourceKind.
 * @param {string} kind
 * @returns {HTMLElement}
 */
export function sourceChip(kind) {
  const nostradamus = String(kind).startsWith('nostradamus');
  return h('span', { class: `chip chip-source${nostradamus ? ' chip-nostradamus' : ''}`, 'data-source': kind },
    icon('database', { size: 16 }), h('span', {}, t(`source.${kind}`)));
}

/**
 * Priority chip of a recommendation (1 = act now, 2 = plan, 3 = info).
 * @param {number} priority
 * @returns {HTMLElement}
 */
export function priorityChip(priority) {
  const ic = priority === 1 ? 'level-high' : priority === 2 ? 'calendar' : 'info';
  return h('span', { class: `chip prio-chip prio-chip-${priority}` }, icon(ic, { size: 16 }), h('span', {}, t(`priority.${priority}`)));
}

/**
 * Human label for a recommendation target (disease id, "root_zone", ...).
 * @param {string} target
 * @returns {string}
 */
export function targetLabel(target) {
  if (!target) return '';
  if (has(`disease.${target}`)) return t(`disease.${target}`);
  if (has(`target.${target}`)) return t(`target.${target}`);
  return humanize(target);
}

/**
 * Section panel with heading.
 * @param {string} id      used for the heading id / test id
 * @param {SVGElement|null} ic
 * @param {string} title
 * @param {...any} children
 * @returns {HTMLElement}
 */
export function panel(id, ic, title, ...children) {
  const headingId = uid(`h-${id}`);
  return h('section', { class: `panel panel-${id}`, 'aria-labelledby': headingId, 'data-testid': `panel-${id}` },
    h('h2', { id: headingId }, ic, h('span', {}, title)),
    ...children);
}

/**
 * "Why?" button that opens the explanation drawer.
 * @param {() => void} onClick
 * @param {{label?: string, testid?: string}} [opts]
 * @returns {HTMLButtonElement}
 */
export function whyButton(onClick, opts = {}) {
  return h('button', {
    type: 'button', class: 'btn btn-secondary btn-why', 'data-testid': opts.testid || 'why-button',
    'aria-haspopup': 'dialog', 'aria-label': opts.label || null, onclick: onClick,
  }, icon('info'), h('span', {}, t('rec.why')));
}

/**
 * Date selection form for replay (explicit submit: no context change on input, WCAG 3.2.2).
 * @param {{value: string, onSubmit: (date: string) => void, quickDates?: string[]|null, mock: boolean, defaultDate: string}} opts
 * @returns {HTMLFormElement}
 */
export function dateForm(opts) {
  const id = uid('date');
  const hintId = uid('date-hint');
  const quick = opts.mock && opts.quickDates && opts.quickDates.length ? opts.quickDates : null;
  const input = h('input', {
    type: 'date', id, name: 'date', value: opts.value, required: true, min: '1991-01-01', max: todayIso(),
    'aria-describedby': hintId, 'data-testid': 'date-input',
  });
  const form = h('form', {
    class: 'date-form', 'data-testid': 'date-form', novalidate: true,
    onsubmit: (event) => {
      event.preventDefault();
      if (/^\d{4}-\d{2}-\d{2}$/.test(input.value)) {
        input.removeAttribute('aria-invalid');
        opts.onSubmit(input.value);
      } else {
        input.setAttribute('aria-invalid', 'true');
        input.focus();
      }
    },
  },
  h('label', { for: id }, icon('calendar'), h('span', {}, t('date.label'))),
  h('div', { class: 'date-row' },
    input,
    h('button', { type: 'submit', class: 'btn', 'data-testid': 'date-submit' }, t('date.show'))),
  h('p', { id: hintId, class: 'vh' }, quick ? t('date.mock_available', { dates: quick.map(fmtDate).join(', ') }) : t('date.hint')),
  h('div', { class: 'quick-dates', role: 'group', 'aria-label': quick ? t('date.quick') : t('date.label') },
    quick
      ? quick.map((d) => h('button', {
        type: 'button', class: `btn btn-secondary btn-small${d === opts.value ? ' is-current' : ''}`,
        'aria-pressed': d === opts.value ? 'true' : 'false', 'data-date': d, onclick: () => opts.onSubmit(d),
      }, fmtDate(d)))
      : h('button', { type: 'button', class: 'btn btn-secondary btn-small', onclick: () => opts.onSubmit(opts.defaultDate) },
        t('date.today'))));
  return form;
}

/**
 * Notice above a "today" card that is not today's: the newest card saved on this device is shown
 * because the live card could not be loaded (offline) or is from an earlier day.
 * @param {any} card
 * @param {boolean} fallback  true = a different saved card replaced the missing live card
 * @returns {HTMLElement}
 */
export function savedCardNotice(card, fallback) {
  return h('p', { class: 'msg msg-warn saved-card', role: 'status', 'data-testid': 'saved-card-notice' },
    icon('history'), h('span', {}, t(fallback ? 'card.offline_fallback' : 'card.not_today', { date: fmtDate(card.date) })));
}

/**
 * Fixed "mock data" label for demo mode (also visible in screenshots of scrolled views).
 * @returns {HTMLElement}
 */
export function mockLabel() {
  return h('div', { class: 'mock-watermark', 'aria-hidden': 'true', 'data-testid': 'mock-watermark' }, t('mock.watermark'));
}

/**
 * Replay (historical) badge with explanation.
 * @returns {HTMLElement}
 */
export function replayBadge() {
  return h('p', { class: 'replay', 'data-testid': 'replay-badge' },
    h('span', { class: 'badge badge-replay' }, icon('history'), h('span', {}, t('card.replay'))),
    h('span', { class: 'small replay-hint' }, t('card.replay_hint')));
}

/**
 * Error / empty-state box.
 * @param {string} text
 * @param {{level?: 'info'|'warn'|'error', action?: {label: string, onClick: () => void}, testid?: string}} [opts]
 * @returns {HTMLElement}
 */
export function messageBox(text, opts = {}) {
  const level = opts.level || 'info';
  return h('div', { class: `msg msg-${level}`, role: level === 'error' ? 'alert' : 'status', 'data-testid': opts.testid || 'message' },
    icon(level === 'info' ? 'info' : 'level-moderate'), h('span', {}, text),
    opts.action ? h('button', { type: 'button', class: 'btn btn-small', onclick: opts.action.onClick }, opts.action.label) : null);
}

/**
 * Translate a data-loading error to a user message.
 * @param {any} err  HttpError
 * @param {{date?: string}} [ctx]
 * @returns {{text: string, level: 'info'|'warn'|'error'}}
 */
export function describeError(err, ctx = {}) {
  if (err && err.status === 404) return { text: t('card.not_found', { date: ctx.date ? fmtDate(ctx.date) : '' }), level: 'info' };
  // offline = the service worker had no saved copy (its 503 carries offline: true) or no network at all
  if (err && (err.offline || err.status === 0)) return { text: t('card.offline_missing'), level: 'warn' };
  // a server 503 means the engine could not get its input data (e.g. weather service unreachable)
  if (err && err.status === 503) return { text: t('card.unavailable'), level: 'warn' };
  return { text: t('card.error', { status: err && err.status ? err.status : '?' }), level: 'error' };
}
