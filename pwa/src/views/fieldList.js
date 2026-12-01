// SPDX-License-Identifier: Apache-2.0
/**
 * Field list: one card per field with the overall traffic light, crop and growth stage for the
 * selected date. Risk cards are requested in parallel; each card fills in when its data arrives.
 * @module views/fieldList
 */
import { h, append, clear } from '../dom.js';
import { icon } from '../icons.js';
import { t, fmtNum, fmtDate, getLang, stageLabel } from '../i18n.js';
import { fieldIdOf, todayIso } from '../api.js';
import { levelBadge, droughtBadge, dateForm, replayBadge, describeError } from './common.js';

/**
 * Render the field list into `main`.
 * @param {HTMLElement} main
 * @param {any} ctx  view context
 */
export async function renderFieldList(main, ctx) {
  const { client } = ctx;
  const defaultDate = await client.defaultDate();
  const date = ctx.params.get('date') || ctx.state.date || defaultDate;
  ctx.state.date = date;
  ctx.defaultDate = defaultDate;
  const [fieldsRes, sitesRes, quickDates] = await Promise.all([
    client.getFields(ctx.fetchOpts),
    client.getSites(ctx.fetchOpts).catch(() => null),
    client.availableDates().catch(() => null),
  ]);
  if (!ctx.isCurrent()) return;
  const sites = new Map(((sitesRes && sitesRes.data) || []).map((s) => [s.id, s]));
  const features = (fieldsRes.data && fieldsRes.data.features) || [];
  const groups = new Map();
  for (const f of features) {
    const siteId = f.properties.site_id || '';
    if (!groups.has(siteId)) groups.set(siteId, []);
    groups.get(siteId).push(f);
  }

  const page = h('div', { class: 'view view-list' },
    h('h1', { tabindex: '-1' }, icon('list', { size: 26 }), h('span', {}, t('list.title'))),
    dateForm({
      value: date, defaultDate, mock: client.mock, quickDates,
      onSubmit: (d) => ctx.navigate(`#/?date=${d}`),
    }),
    date < todayIso() ? replayBadge() : null,
    [...groups.entries()].map(([siteId, list]) => {
      const site = sites.get(siteId);
      const headingId = `site-${siteId}`;
      return h('section', { class: 'site-group', 'aria-labelledby': headingId },
        h('h2', { id: headingId }, icon('pin'), h('span', {}, site ? site.name : siteId)),
        h('ul', { class: 'field-grid', 'data-testid': 'field-list' }, list.map((f) => fieldCard(f, date, ctx))));
    }));
  main.replaceChildren(page);
}

/**
 * One field card (link to the field view). Fills in asynchronously.
 * @param {any} feature  GeoJSON Feature
 * @param {string} date
 * @param {any} ctx
 * @returns {HTMLLIElement}
 */
function fieldCard(feature, date, ctx) {
  const p = feature.properties;
  const id = fieldIdOf(feature);
  const levelSlot = h('span', { class: 'fc-level' }, levelBadge(null));
  const gsSlot = h('span', { class: 'fc-gs' }, '…');
  const droughtSlot = h('span', { class: 'fc-drought' });
  const link = h('a', {
    class: 'field-card', href: `#/field/${encodeURIComponent(id)}?date=${date}`,
    'data-testid': 'field-card', 'data-field-id': id,
  },
  h('span', { class: 'fc-top' }, h('span', { class: 'fc-name' }, p.name), levelSlot),
  h('span', { class: 'fc-meta' }, [
    t(`crop.${p.crop}`),
    t('list.area', { area: fmtNum(p.area_ha, 1) }),
    p.irrigated ? t('list.irrigated') : t('list.rainfed'),
  ].join(' · ')),
  gsSlot,
  droughtSlot);

  const request = date === ctx.defaultDate
    ? ctx.client.getLiveRiskCard(id, date, getLang(), ctx.fetchOpts)
    : ctx.client.getRiskCard(id, date, getLang(), ctx.fetchOpts);
  request.then(({ data: card, fallback }) => {
    if (!ctx.isCurrent()) return;
    ctx.trackCard(card);
    if (fallback) link.dataset.savedDate = card.date;
    link.classList.add(`edge-${card.overall_level}`);
    levelSlot.replaceChildren(levelBadge(card.overall_level, { overall: true, testid: 'field-card-level' }));
    // append() skips null; the DOM's replaceChildren() would render a null child as the text "null"
    append(clear(gsSlot), [
      icon('leaf', { size: 16 }),
      h('span', {}, `${t('gs.zadoks', { z: card.growth_stage.zadoks })} · ${stageLabel(card.growth_stage)}`),
      fallback ? h('span', { class: 'small muted block', 'data-testid': 'saved-card-date' }, t('list.saved_card', { date: fmtDate(card.date) })) : null,
    ]);
    droughtSlot.replaceChildren(droughtBadge(card.drought.cdi_class, { prefix: true }));
  }).catch((err) => {
    if (!ctx.isCurrent()) return;
    link.classList.add('edge-none');
    levelSlot.replaceChildren(levelBadge('none', { overall: true, testid: 'field-card-level' }));
    gsSlot.replaceChildren(err && err.status === 404 ? t('list.no_card') : describeError(err, { date }).text);
  });
  return h('li', {}, link);
}
