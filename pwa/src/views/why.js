// SPDX-License-Identifier: Apache-2.0
/**
 * "Why?" drawer: explains a recommendation (or a drought / disease score) with its drivers,
 * the data sources it is based on (provenance) and its limitations. Uses the native modal
 * <dialog> (focus is trapped, Esc closes) and returns focus to the button that opened it.
 * @module views/why
 */
import { h } from '../dom.js';
import { icon } from '../icons.js';
import { t, fmtNum, fmtEur } from '../i18n.js';
import { sourceChip, mockLabel } from './common.js';
import { sourceItem } from './riskCard.js';

/**
 * @typedef {Object} WhyOptions
 * @property {string} title
 * @property {string} [summary]
 * @property {any} [explanation]   Explanation (drivers, data_sources ids, limitations)
 * @property {any[]} [drivers]      drivers when there is no Explanation (drought / disease)
 * @property {string[]} [sourceKinds]
 * @property {any} card             RiskCard (for DataSourceRef lookup)
 * @property {number} [confidence]
 * @property {any} [economic]       effective EconomicAssessment
 */

/**
 * Open the drawer.
 * @param {WhyOptions} opts
 */
export function openWhy(opts) {
  const dialog = /** @type {HTMLDialogElement} */ (document.getElementById('why-dialog'));
  if (!dialog) return;
  const trigger = document.activeElement;
  const expl = opts.explanation || null;
  const drivers = expl ? expl.drivers || [] : opts.drivers || [];
  const sourceIds = expl ? expl.data_sources || [] : [];
  const limitations = expl ? expl.limitations || [] : [];
  const refs = sourceIds.map((id) => (opts.card.data_sources || []).find((s) => s.id === id) || { id, name: id, provider: '' });

  const close = h('button', {
    type: 'button', class: 'btn btn-icon btn-secondary', 'data-testid': 'why-close', 'aria-label': t('why.close'),
    onclick: () => dialog.close(),
  }, icon('close'));

  dialog.replaceChildren(h('div', { class: 'drawer-inner' },
    h('div', { class: 'drawer-head' }, h('h2', { id: 'why-title' }, icon('info'), h('span', {}, t('why.title'))), close),
    h('div', { class: 'drawer-body' },
      document.documentElement.classList.contains('mock-mode') ? mockLabel() : null,
      h('p', { class: 'why-subject' }, opts.title),
      opts.summary ? h('p', {}, opts.summary) : null,
      opts.confidence !== undefined && opts.confidence !== null
        ? h('p', { class: 'small muted', 'data-testid': 'why-confidence' },
          t('rec.confidence', { pct: Math.round(Number(opts.confidence) * 100) }), ' – ', t('why.confidence_note'))
        : null,
      opts.economic ? economicNote(opts.economic) : null,
      h('h3', {}, t('why.drivers')),
      drivers.length ? driversTable(drivers) : h('p', { class: 'muted' }, t('why.no_drivers')),
      h('h3', {}, t('why.sources')),
      refs.length
        ? h('ul', { class: 'src-list', 'data-testid': 'why-sources' }, refs.map(sourceItem))
        : h('div', { class: 'chip-row' }, (opts.sourceKinds || []).map(sourceChip)),
      h('h3', {}, t('why.limitations')),
      limitations.length
        ? h('ul', { class: 'limitations', 'data-testid': 'why-limitations' }, limitations.map((key) => h('li', {}, t(key))))
        : h('p', { class: 'muted' }, t('why.no_limitations')))));

  dialog.onclose = () => {
    if (trigger && typeof trigger.focus === 'function' && document.contains(trigger)) trigger.focus();
  };
  dialog.onclick = (event) => { if (event.target === dialog) dialog.close(); };  // click on backdrop
  dialog.showModal();
  close.focus();
}

/** Close the drawer if open (e.g. on navigation). */
export function closeWhy() {
  const dialog = /** @type {HTMLDialogElement} */ (document.getElementById('why-dialog'));
  if (dialog && dialog.open) dialog.close();
}

/** Display form of the engine's driver units ("0-1" scores are shown without a unit). */
const UNIT_LABELS = { '0-1': '', degC: '°C', 'EUR/ha': '€/ha', 'EUR/t': '€/t' };
function unitLabel(unit) {
  if (!unit) return '';
  return Object.prototype.hasOwnProperty.call(UNIT_LABELS, unit) ? UNIT_LABELS[unit] : unit;
}

function driversTable(drivers) {
  const maxAbs = Math.max(...drivers.map((d) => Math.abs(Number(d.weight) || 0)), 0);
  return h('table', { class: 'drivers', 'data-testid': 'why-drivers' },
    h('caption', { class: 'vh' }, t('why.drivers')),
    h('thead', {}, h('tr', {},
      h('th', { scope: 'col' }, t('why.factor')),
      h('th', { scope: 'col' }, t('why.value')),
      h('th', { scope: 'col' }, t('why.effect')))),
    h('tbody', {}, drivers.map((d) => {
      const w = Number(d.weight) || 0;
      const bar = h('span', { class: `wbar ${w >= 0 ? 'wbar-up' : 'wbar-down'}` });
      bar.style.width = `${maxAbs > 0 ? Math.round((Math.abs(w) / maxAbs) * 100) : 0}%`;
      const effect = w === 0 ? t('why.effect_na')
        : t(w > 0 ? 'why.effect_up' : 'why.effect_down', { w: fmtNum(w, 2, { signed: true }) });
      return h('tr', {},
        h('th', { scope: 'row' }, t(d.key), h('span', { class: 'small muted block' }, t(`source.${d.source}`))),
        h('td', { class: 'num' }, `${fmtNum(d.value, 2)}${unitLabel(d.unit) ? ` ${unitLabel(d.unit)}` : ''}`),
        h('td', {}, h('span', { class: 'wbar-track', 'aria-hidden': 'true' }, bar), h('span', { class: 'small' }, effect)));
    })));
}

function economicNote(e) {
  return h('p', { class: 'econ-note' }, icon('euro'), h('span', {}, t('why.economic', {
    avoidable: fmtEur(e.avoidable_loss_eur_ha), cost: fmtEur(e.treatment_cost_eur_ha),
    net: fmtEur(e.net_benefit_eur_ha, { signed: true }), decision: t(`decision.${e.decision}`),
    yield: fmtNum(e.yield_potential_t_ha, 1),
  })));
}
