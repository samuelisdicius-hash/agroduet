// SPDX-License-Identifier: Apache-2.0
/**
 * Risk card: overall traffic light, growth stage, drought class with 7-day outlook, disease bars,
 * prioritised recommendations with an economic box and a "Why?" drawer, and the provenance list.
 * Input is the RiskCard JSON exactly as defined in agroduet/models.py.
 * @module views/riskCard
 */
import { h } from '../dom.js';
import { icon } from '../icons.js';
import { t, fmtNum, fmtEur, fmtDate, fmtDateTime, stageLabel, explanationText } from '../i18n.js';
import { effectiveEconomic } from '../economics.js';
import {
  levelBadge, droughtBadge, outlookChip, sourceChip, priorityChip, targetLabel, panel, whyButton,
} from './common.js';

const DECISION_ICON = { treat: 'fungicide', do_not_treat: 'no_fungicide', borderline: 'scouting' };

/**
 * Build the risk card element.
 * @param {any} card   RiskCard
 * @param {any} field  FieldParcel properties (+ id)
 * @param {any} ctx    view context (state, client, openWhy)
 * @returns {HTMLElement}
 */
export function renderRiskCard(card, field, ctx) {
  return h('article', { class: 'risk-card', 'data-testid': 'risk-card', 'data-field-id': card.field_id, 'data-date': card.date },
    labNotice(),
    overallSection(card),
    growthSection(card),
    droughtSection(card, ctx),
    diseaseSection(card, ctx),
    recommendationSection(card, ctx),
    sourcesSection(card));
}

/** Permanent notice on every risk card: lab prototype, uncalibrated, not validated (review fix 2026-11-30). */
function labNotice() {
  return h('p', { class: 'msg msg-info lab-notice', role: 'note', 'data-testid': 'lab-notice' },
    icon('info'), h('span', {}, t('card.lab_notice')));
}

function overallSection(card) {
  return panel('overall', icon('leaf'), t('card.title', { date: fmtDate(card.date) }),
    h('div', { class: 'overall-row' },
      h('span', { class: 'muted' }, t('card.overall')),
      levelBadge(card.overall_level, { overall: true, testid: 'overall-level' })),
    h('p', { class: 'small muted' },
      t('card.generated', { time: fmtDateTime(card.generated_at) }), ' · ',
      t('card.valid_until', { time: fmtDateTime(card.offline_valid_until) }), ' · ',
      `v${card.version}`));
}

function growthSection(card) {
  const gs = card.growth_stage;
  return panel('growth', icon('leaf'), t('gs.title'),
    h('p', { class: 'gs-main', 'data-testid': 'growth-stage' },
      h('strong', {}, t('gs.zadoks', { z: gs.zadoks })), ' · ', stageLabel(gs)),
    h('p', { class: 'small muted' }, t('gs.gdd', { gdd: fmtNum(gs.gdd_since_sowing, 0) })),
    h('div', { class: 'panel-foot' }, sourceChip(gs.source)));
}

function droughtSection(card, ctx) {
  const d = card.drought;
  const rows = [
    ['drought.spi_1', d.spi_1 === null || d.spi_1 === undefined ? t('common.na') : fmtNum(d.spi_1, 1, { signed: true })],
    ['drought.spi_3', d.spi_3 === null || d.spi_3 === undefined ? t('common.na') : fmtNum(d.spi_3, 1, { signed: true })],
    ['drought.sm_pct', d.soil_moisture_percentile === null || d.soil_moisture_percentile === undefined
      ? t('common.na') : t('drought.percentile', { p: fmtNum(d.soil_moisture_percentile, 0) })],
    ['drought.deficit', d.water_deficit_mm === null || d.water_deficit_mm === undefined ? t('common.na') : `${fmtNum(d.water_deficit_mm, 0)} mm`],
    ['drought.ndvi_z', d.ndvi_anomaly_z === null || d.ndvi_anomaly_z === undefined ? t('common.na') : fmtNum(d.ndvi_anomaly_z, 1, { signed: true })],
  ];
  return panel('drought', icon('drought'), t('drought.title'),
    h('div', { class: 'badge-row' }, droughtBadge(d.cdi_class, { prefix: true, testid: 'drought-badge' }), outlookChip(d.outlook_7d)),
    h('dl', { class: 'kv' }, rows.map(([k, v]) => h('div', { class: 'kv-row' }, h('dt', {}, t(k)), h('dd', {}, v)))),
    h('div', { class: 'panel-foot' },
      sourceChip(d.source),
      whyButton(() => ctx.openWhy({
        title: t('drought.why_title'),
        summary: t('drought.why_summary', { cls: t(`drought.class.${d.cdi_class}`), outlook: t(`outlook.${d.outlook_7d}`) }),
        drivers: d.drivers, sourceKinds: [d.source], card,
      }), { label: `${t('rec.why')} – ${t('drought.title')}`, testid: 'why-drought' })));
}

function diseaseSection(card, ctx) {
  const list = [...card.diseases].sort((a, b) => b.score - a.score);
  return panel('disease', icon('leaf'), t('disease.title'),
    list.length
      ? h('ul', { class: 'dz-list' }, list.map((d) => diseaseRow(d, card, ctx)))
      : h('p', {}, t('disease.none')));
}

function diseaseRow(d, card, ctx) {
  const pct = Math.round(Number(d.score) * 100);
  const name = t(`disease.${d.disease}`);
  const fill = h('span', { class: `bar-fill fill-${d.level}` });
  fill.style.width = `${Math.max(0, Math.min(100, pct))}%`;
  const forecast = (d.forecast_scores || []).map((s) => fmtNum(Math.round(Number(s) * 100), 0));
  return h('li', { class: 'dz', 'data-testid': 'disease-row', 'data-disease': d.disease, 'data-level': d.level },
    h('div', { class: 'dz-head' }, h('span', { class: 'dz-name' }, name), levelBadge(d.level)),
    h('div', {
      class: 'bar', role: 'meter', 'aria-valuemin': '0', 'aria-valuemax': '100', 'aria-valuenow': String(pct),
      'aria-valuetext': `${pct} / 100 – ${t(`level.${d.level}`)}`, 'aria-label': t('disease.score_label', { disease: name }),
    }, fill),
    h('p', { class: 'dz-meta' },
      h('span', {}, t('disease.score', { score: pct })),
      h('span', {}, t('disease.events', { n: d.infection_events_14d })),
      forecast.length ? h('span', {}, `${t('disease.forecast')}: ${forecast.join(' → ')}`) : null),
    h('div', { class: 'panel-foot' },
      sourceChip(d.source),
      whyButton(() => ctx.openWhy({
        title: name,
        summary: t('disease.why_summary', { disease: name, score: pct, level: t(`level.${d.level}`) }),
        drivers: d.drivers, sourceKinds: [d.source], card,
      }), { label: `${t('rec.why')} – ${name}`, testid: 'why-disease' })));
}

function recommendationSection(card, ctx) {
  const recs = [...card.recommendations].sort((a, b) => a.priority - b.priority || b.confidence - a.confidence);
  return panel('recs', icon('check'), t('rec.title'),
    recs.length
      ? h('ol', { class: 'rec-list' }, recs.map((r) => recommendationItem(r, card, ctx)))
      : h('p', {}, t('rec.none')));
}

/**
 * Short name of a recommendation ("Fungicide (Brown rust)"), unique on a card (kind + target).
 * @param {any} r  Recommendation
 * @returns {string}
 */
function recommendationName(r) {
  return `${t(`kind.${r.kind}`)}${r.target ? ` (${targetLabel(r.target)})` : ''}`;
}

function recommendationItem(r, card, ctx) {
  const text = explanationText(r.explanation, ctx.client.rendersText);
  const name = recommendationName(r);
  const details = [];
  if (r.window_start || r.window_end) {
    details.push(h('span', {}, icon('calendar', { size: 16 }),
      t('rec.window', { start: fmtDate(r.window_start || r.window_end), end: fmtDate(r.window_end || r.window_start) })));
  }
  if (r.amount !== null && r.amount !== undefined) {
    details.push(h('span', {}, icon('droplet', { size: 16 }), t('rec.amount', { amount: fmtNum(r.amount, 0) })));
  }
  return h('li', { class: `rec prio-${r.priority}`, 'data-testid': 'recommendation', 'data-kind': r.kind, 'data-priority': r.priority },
    h('div', { class: 'rec-head' },
      priorityChip(r.priority),
      h('span', { class: 'rec-kind' }, icon(r.kind), h('span', {}, t(`kind.${r.kind}`)),
        r.target ? h('span', { class: 'muted' }, ` · ${targetLabel(r.target)}`) : null)),
    h('p', { class: 'rec-text' }, text),
    details.length ? h('p', { class: 'rec-details small' }, details) : null,
    r.economic ? economicBox(r.economic, ctx, t('econ.title_for', { rec: name })) : null,
    h('div', { class: 'rec-foot' },
      h('span', { class: 'small muted' }, t('rec.confidence', { pct: Math.round(Number(r.confidence) * 100) })),
      whyButton(() => ctx.openWhy({
        title: text, explanation: r.explanation, card, confidence: r.confidence,
        economic: r.economic ? effectiveEconomic(r.economic, ctx.state.settings) : null,
      }), { label: `${t('rec.why')} – ${name}` })));
}

/**
 * Economic box (per hectare), recalculated when the user set price/cost overrides.
 * The box is a region landmark; its accessible name includes the recommendation, because a card can carry
 * several boxes (e.g. two "treat" items) and landmarks with the same role should have distinct names
 * (axe-core rule landmark-unique; defect D8).
 * @param {any} econ  EconomicAssessment
 * @param {any} ctx
 * @param {string} [label]  accessible name, e.g. "Economic check per hectare: Fungicide (Brown rust)"
 * @returns {HTMLElement}
 */
export function economicBox(econ, ctx, label) {
  const e = effectiveEconomic(econ, ctx.state.settings);
  const row = (key, value, opts = {}) => h('div', { class: `kv-row${opts.cls ? ` ${opts.cls}` : ''}` },
    h('dt', {}, t(key)), h('dd', { 'data-testid': opts.testid }, value));
  return h('section', { class: `econ dec-${e.decision}`, 'data-testid': 'econ-box', 'aria-label': label || t('econ.title') },
    h('h3', {}, icon('euro'), h('span', {}, t('econ.title'))),
    h('dl', { class: 'kv' },
      row('econ.yield_potential', `${fmtNum(e.yield_potential_t_ha, 1, { minDigits: 1 })} t/ha`),
      row('econ.expected_loss', `${fmtNum(e.expected_loss_t_ha, 2)} t/ha`),
      row('econ.price', `${fmtEur(e.price_eur_t)}/t`),
      row('econ.avoidable_loss', fmtEur(e.avoidable_loss_eur_ha)),
      row('econ.cost', fmtEur(e.treatment_cost_eur_ha)),
      row('econ.net', fmtEur(e.net_benefit_eur_ha, { signed: true }), { cls: 'net', testid: 'net-benefit' })),
    h('p', { class: `decision decision-${e.decision}`, 'data-testid': 'decision', 'data-decision': e.decision },
      icon(DECISION_ICON[e.decision] || 'info'),
      h('span', {}, h('strong', {}, `${t('econ.decision')}: `), t(`decision.${e.decision}`))),
    e.recalculated
      ? h('p', { class: 'small muted', 'data-testid': 'econ-recalc' }, t('econ.recalc', {
        price: fmtEur(e.price_eur_t), cost: fmtEur(e.treatment_cost_eur_ha),
        sprice: fmtEur(e.server.price_eur_t), scost: fmtEur(e.server.treatment_cost_eur_ha),
        sdecision: t(`decision.${e.server.decision}`),
      }))
      : null,
    e.serverCustom
      ? h('p', { class: 'small muted', 'data-testid': 'econ-server-custom' }, t('econ.server_custom', {
        price: fmtEur(e.price_eur_t), cost: fmtEur(e.treatment_cost_eur_ha),
      }))
      : null);
}

function sourcesSection(card) {
  return panel('sources', icon('database'), t('sources.title'),
    h('ul', { class: 'src-list' }, card.data_sources.map(sourceItem)));
}

/**
 * One provenance entry (DataSourceRef).
 * @param {any} s
 * @returns {HTMLElement}
 */
export function sourceItem(s) {
  const facts = [
    s.provider,
    s.license ? t('why.licence', { l: s.license }) : null,
    s.retrieved_at ? t('why.retrieved', { time: fmtDateTime(s.retrieved_at) }) : null,
    s.freshness_hours !== null && s.freshness_hours !== undefined ? t('why.freshness', { h: fmtNum(s.freshness_hours, 0) }) : null,
  ].filter(Boolean);
  return h('li', { class: 'src', 'data-testid': 'source-item', 'data-source-id': s.id },
    h('div', { class: 'src-name' }, h('strong', {}, s.name),
      s.nostradamus_component ? h('span', { class: 'chip chip-nostradamus' }, `NOSTRADAMUS · ${s.nostradamus_component}`) : null),
    h('p', { class: 'small muted' }, facts.join(' · ')),
    s.url ? h('a', { class: 'src-link small', href: s.url, target: '_blank', rel: 'noopener noreferrer' }, s.url) : null);
}
