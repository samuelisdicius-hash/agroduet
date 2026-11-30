// SPDX-License-Identifier: Apache-2.0
/**
 * Field view: map with the field polygon, field facts, date picker for replay and the risk card.
 * @module views/fieldView
 */
import { h } from '../dom.js';
import { icon } from '../icons.js';
import { t, fmtNum, fmtDate, getLang } from '../i18n.js';
import { fieldIdOf, todayIso } from '../api.js';
import { renderFieldMap } from '../map.js';
import { dateForm, replayBadge, messageBox, describeError, savedCardNotice } from './common.js';
import { renderRiskCard } from './riskCard.js';

/**
 * Render the field view.
 * @param {HTMLElement} main
 * @param {any} ctx
 * @param {string} fieldId
 */
export async function renderFieldView(main, ctx, fieldId) {
  const { client } = ctx;
  const defaultDate = await client.defaultDate();
  const date = ctx.params.get('date') || ctx.state.date || defaultDate;
  ctx.state.date = date;
  const [fieldsRes, quickDates] = await Promise.all([
    client.getFields(ctx.fetchOpts),
    client.availableDates(fieldId).catch(() => null),
  ]);
  if (!ctx.isCurrent()) return;
  const features = (fieldsRes.data && fieldsRes.data.features) || [];
  const feature = features.find((f) => fieldIdOf(f) === fieldId);
  if (!feature) {
    main.replaceChildren(h('div', { class: 'view' },
      h('h1', { tabindex: '-1' }, t('field.not_found')),
      h('p', {}, h('a', { class: 'btn', href: '#/' }, icon('arrow-left'), h('span', {}, t('field.back'))))));
    return;
  }
  const field = { ...feature.properties, id: fieldId, geometry: feature.geometry };
  const others = features.filter((f) => f !== feature && f.properties.site_id === field.site_id);

  const replaySlot = h('div', { class: 'replay-slot' });
  const cardSlot = h('div', { class: 'card-slot', 'aria-busy': 'true' }, h('p', { class: 'loading' }, t('common.loading')));
  const mapEl = h('div', {
    class: 'map', role: 'region', 'aria-label': t('field.map_label', { name: field.name }), 'data-testid': 'field-map',
  });
  const mapNote = h('p', { class: 'small muted map-note', 'data-testid': 'map-note' });

  const page = h('div', { class: 'view view-field' },
    h('div', { class: 'title-row' },
      h('a', {
        class: 'btn btn-secondary btn-icon', href: `#/?date=${date}`, 'aria-label': t('field.back'),
        title: t('field.back'), 'data-testid': 'back-link',
      }, icon('arrow-left')),
      h('h1', { tabindex: '-1' }, field.name)),
    dateForm({
      value: date, defaultDate, mock: client.mock, quickDates,
      onSubmit: (d) => ctx.navigate(`#/field/${encodeURIComponent(fieldId)}?date=${d}`),
    }),
    replaySlot,
    // DOM/reading order map -> risk card -> facts (mobile shows the card right after the map);
    // on wide screens CSS grid areas place map and facts left, the card right.
    h('div', { class: 'field-layout' },
      h('div', { class: 'fl-map' }, mapEl, mapNote),
      cardSlot,
      h('div', { class: 'fl-facts' },
        factsPanel(field),
        h('a', { class: 'btn btn-block', href: `#/scout/${encodeURIComponent(fieldId)}`, 'data-testid': 'scout-link' },
          icon('scouting'), h('span', {}, t('field.scout_button'))))));
  main.replaceChildren(page);

  mountMap(mapEl, mapNote, field, others, ctx);

  // "Today" is the live card: the API request carries no date (the server uses the field site's own
  // date), so the offline copy is found again on the next day; if it is not saved, the newest saved
  // card of the field is shown with a notice (offline-first, review fix 2026-11-30).
  const live = date === defaultDate;
  try {
    const { data: card, meta, fallback } = live
      ? await client.getLiveRiskCard(fieldId, date, getLang(), ctx.fetchOpts)
      : { ...(await client.getRiskCard(fieldId, date, getLang(), ctx.fetchOpts)), fallback: false };
    if (!ctx.isCurrent()) return;
    ctx.trackCard(card);
    ctx.state.lastZadoks[fieldId] = card.growth_stage.zadoks;
    const notices = [];
    // offline with an older saved copy of the live card (e.g. the next morning), or a fallback card
    const olderSaved = !client.mock && meta && meta.fromCache && !navigator.onLine && card.date < todayIso();
    if (live && (fallback || olderSaved)) notices.push(savedCardNotice(card, fallback));
    if (card.mode === 'replay') notices.push(replayBadge());
    replaySlot.replaceChildren(...notices);
    cardSlot.replaceChildren(renderRiskCard(card, field, ctx));
  } catch (err) {
    if (!ctx.isCurrent()) return;
    const info = describeError(err, { date });
    cardSlot.replaceChildren(messageBox(info.text, {
      level: info.level, testid: 'card-message',
      action: err && err.status !== 404 ? { label: t('card.retry'), onClick: () => ctx.rerender() } : undefined,
    }));
  } finally {
    cardSlot.removeAttribute('aria-busy');
  }
}

/**
 * Mount the Leaflet map (non-blocking) and explain what the background shows.
 */
async function mountMap(mapEl, mapNote, field, others, ctx) {
  try {
    const handle = await renderFieldMap(mapEl, field, others, { tiles: ctx.state.settings.tiles, online: navigator.onLine });
    if (!ctx.isCurrent()) { handle.destroy(); return; }
    ctx.onCleanup(() => handle.destroy());
    if (!handle.tiles) {
      mapNote.replaceChildren(icon('map', { size: 16 }), h('span', {},
        ctx.state.settings.tiles ? t('field.map_offline') : t('field.map_tiles_off')));
    } else {
      mapNote.replaceChildren();
    }
  } catch (err) {
    mapNote.textContent = t('field.map_error');
  }
}

function factsPanel(field) {
  const rows = [
    ['field.crop', t(`crop.${field.crop}`)],
    ['field.sowing', fmtDate(field.sowing_date)],
    ['field.area', `${fmtNum(field.area_ha, 1)} ha`],
    ['field.expected_yield', `${fmtNum(field.expected_yield_t_ha, 1)} t/ha`],
    ['field.water', field.irrigated ? t('list.irrigated') : t('list.rainfed')],
    ['field.fc', field.soil_field_capacity_mm ? `${fmtNum(field.soil_field_capacity_mm, 0)} mm` : t('common.na')],
  ];
  return h('section', { class: 'panel panel-facts', 'aria-label': t('field.facts') },
    h('dl', { class: 'kv' }, rows.map(([k, v]) => h('div', { class: 'kv-row' }, h('dt', {}, t(k)), h('dd', {}, v)))),
    h('p', { class: 'small muted' }, t('field.sowing_note')));
}
