// SPDX-License-Identifier: Apache-2.0
/**
 * Scouting form (Observation: disease, severity 0-5, Zadoks, note, optional GPS) and outbox.
 * Observations are saved to the IndexedDB outbox first and sent to POST /api/v1/observations
 * when online; `client_id` (UUID generated on the device) makes the upload idempotent.
 * @module views/scout
 */
import { h, uid } from '../dom.js';
import { icon } from '../icons.js';
import { t, fmtDateTime } from '../i18n.js';
import { fieldIdOf } from '../api.js';
import { newClientId, queueObservation, listOutbox, deleteItem } from '../outbox.js';

/** Diseases offered per crop (DiseaseId values of agroduet/models.py). */
export const CROP_DISEASES = {
  winter_wheat: ['septoria_tritici', 'yellow_rust', 'brown_rust', 'powdery_mildew', 'fusarium_head_blight'],
  winter_barley: ['net_blotch', 'powdery_mildew', 'brown_rust', 'yellow_rust'],
  spring_barley: ['net_blotch', 'powdery_mildew', 'brown_rust', 'yellow_rust'],
  grain_maize: [],
};
const ALL_DISEASES = ['septoria_tritici', 'yellow_rust', 'brown_rust', 'powdery_mildew', 'fusarium_head_blight', 'net_blotch'];
const OBS_KINDS = ['disease', 'pest', 'drought_symptom', 'growth_stage', 'note'];
const NOTE_MAX = 1000;

/**
 * Render the scouting view.
 * @param {HTMLElement} main
 * @param {any} ctx
 * @param {string|undefined} fieldId  preselected field
 */
export async function renderScout(main, ctx, fieldId) {
  let features = [];
  try {
    const res = await ctx.client.getFields(ctx.fetchOpts);
    features = (res.data && res.data.features) || [];
  } catch (err) {
    features = [];
  }
  if (!ctx.isCurrent()) return;
  const fields = features.map((f) => ({ id: fieldIdOf(f), name: f.properties.name, crop: f.properties.crop }));
  if (fieldId && !fields.some((f) => f.id === fieldId)) fields.push({ id: fieldId, name: fieldId, crop: null });
  const initialField = fieldId || (fields[0] && fields[0].id) || '';

  const ids = {
    field: uid('obs-field'), kind: uid('obs-kind'), disease: uid('obs-disease'), zadoks: uid('obs-zadoks'),
    zadoksErr: uid('obs-zadoks-err'), note: uid('obs-note'), noteHint: uid('obs-note-hint'), gps: uid('obs-gps'),
    sevHint: uid('obs-sev-hint'),
  };
  const fieldSel = h('select', { id: ids.field, name: 'field_id', required: true, 'data-testid': 'scout-field' },
    fields.map((f) => h('option', { value: f.id, selected: f.id === initialField }, f.name)));
  const kindSel = h('select', { id: ids.kind, name: 'kind', 'data-testid': 'scout-kind' },
    OBS_KINDS.map((k) => h('option', { value: k }, t(`obs.${k}`))));
  const diseaseSel = h('select', { id: ids.disease, name: 'disease', 'data-testid': 'scout-disease' });
  const diseaseWrap = h('div', { class: 'form-row' }, h('label', { for: ids.disease }, t('scout.disease')), diseaseSel);
  const zadoks = h('input', {
    id: ids.zadoks, name: 'zadoks', type: 'number', inputmode: 'numeric', min: '0', max: '99', step: '1',
    'aria-describedby': ids.zadoksErr, 'data-testid': 'scout-zadoks',
  });
  const zadoksErr = h('p', { id: ids.zadoksErr, class: 'field-error', hidden: true }, t('scout.invalid_zadoks'));
  const note = h('textarea', {
    id: ids.note, name: 'note', rows: '3', maxlength: String(NOTE_MAX), 'aria-describedby': ids.noteHint, 'data-testid': 'scout-note',
  });
  const gps = h('input', { id: ids.gps, name: 'gps', type: 'checkbox', 'data-testid': 'scout-gps' });
  const status = h('p', { class: 'form-status', role: 'status', 'aria-live': 'polite', 'data-testid': 'scout-status' });
  const submit = h('button', { type: 'submit', class: 'btn btn-block', 'data-testid': 'scout-submit' }, icon('send'), h('span', {}, t('scout.submit')));

  const severity = h('fieldset', { class: 'seg', 'aria-describedby': ids.sevHint },
    h('legend', {}, t('scout.severity')),
    h('p', { id: ids.sevHint, class: 'small muted' }, t('scout.severity_hint')),
    h('div', { class: 'seg-options' },
      ['', '0', '1', '2', '3', '4', '5'].map((v) => h('label', { class: 'seg-option' },
        h('input', { type: 'radio', name: 'severity', value: v, checked: v === '', 'data-testid': `scout-severity-${v === '' ? 'none' : v}` }),
        h('span', {}, v === '' ? t('scout.severity_none') : v)))));

  const updateDiseases = () => {
    const field = fields.find((f) => f.id === fieldSel.value);
    const list = field && field.crop && CROP_DISEASES[field.crop] ? CROP_DISEASES[field.crop] : ALL_DISEASES;
    const previous = diseaseSel.value;
    diseaseSel.replaceChildren(h('option', { value: '' }, t('scout.disease_unknown')),
      ...list.map((d) => h('option', { value: d }, t(`disease.${d}`))));
    if (list.includes(previous)) diseaseSel.value = previous;
  };
  const updateKind = () => {
    const isDisease = kindSel.value === 'disease';
    diseaseWrap.hidden = !isDisease;
    diseaseSel.disabled = !isDisease;
  };
  const prefillZadoks = () => {
    const z = ctx.state.lastZadoks[fieldSel.value];
    zadoks.placeholder = z !== undefined ? String(z) : '';
  };
  fieldSel.addEventListener('change', () => { updateDiseases(); prefillZadoks(); });
  kindSel.addEventListener('change', updateKind);
  updateDiseases();
  updateKind();
  prefillZadoks();

  const form = h('form', { class: 'panel scout-form', 'data-testid': 'scout-form', novalidate: true, 'aria-labelledby': 'scout-title' },
    h('div', { class: 'form-row' }, h('label', { for: ids.field }, t('scout.field')), fieldSel),
    h('div', { class: 'form-row' }, h('label', { for: ids.kind }, t('scout.kind')), kindSel),
    diseaseWrap,
    severity,
    h('div', { class: 'form-row' }, h('label', { for: ids.zadoks }, t('scout.zadoks')), zadoks, zadoksErr),
    h('div', { class: 'form-row' }, h('label', { for: ids.note }, t('scout.note')), note,
      h('p', { id: ids.noteHint, class: 'small muted' }, t('scout.note_hint', { n: NOTE_MAX }))),
    h('div', { class: 'form-row check-row' }, gps, h('label', { for: ids.gps }, t('scout.gps'))),
    submit,
    status);

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const zText = zadoks.value.trim();
    const zNum = Number(zText);
    if (zText !== '' && !(Number.isInteger(zNum) && zNum >= 0 && zNum <= 99)) {
      zadoks.setAttribute('aria-invalid', 'true');
      zadoksErr.hidden = false;
      zadoks.focus();
      return;
    }
    zadoks.removeAttribute('aria-invalid');
    zadoksErr.hidden = true;
    if (!fieldSel.value) { fieldSel.focus(); return; }

    const obs = {
      client_id: newClientId(),
      field_id: fieldSel.value,
      observed_at: new Date().toISOString(),
      kind: kindSel.value,
    };
    if (obs.kind === 'disease' && diseaseSel.value) obs.disease = diseaseSel.value;
    const sev = form.querySelector('input[name="severity"]:checked');
    if (sev && sev.value !== '') obs.severity = Number(sev.value);
    if (zText !== '') obs.zadoks = zNum;
    if (note.value.trim()) obs.note = note.value.trim().slice(0, NOTE_MAX);

    submit.disabled = true;
    let gpsFailed = false;
    try {
      if (gps.checked) {
        status.textContent = t('scout.gps_wait');
        const pos = await getPosition();
        if (pos) {
          obs.lat = Math.round(pos.coords.latitude * 1e6) / 1e6;
          obs.lon = Math.round(pos.coords.longitude * 1e6) / 1e6;
        } else {
          gpsFailed = true;
        }
      }
      await queueObservation(obs, ctx.client.observationsUrl);
      const keepField = fieldSel.value;
      form.reset();
      fieldSel.value = keepField;
      updateDiseases();
      updateKind();
      let pending = await ctx.refreshOutbox();
      let message = t('scout.saved_offline', { n: pending });
      if (navigator.onLine) {
        status.textContent = t('scout.sending');
        const res = await ctx.flushOutbox();
        pending = res ? res.pending : pending;
        message = res && res.pending === 0 && res.rejected === 0 ? t('scout.sent') : t('scout.saved_offline', { n: pending });
      }
      ctx.registerSync();
      status.textContent = gpsFailed ? `${message} ${t('scout.gps_failed')}` : message;
    } catch (err) {
      status.textContent = t('scout.save_error');
    } finally {
      submit.disabled = false;
    }
  });

  const outboxList = h('ul', { class: 'outbox-list', 'data-testid': 'outbox-list' });
  const outboxSummary = h('p', { class: 'small muted', 'data-testid': 'outbox-summary' });
  const sendNow = h('button', {
    type: 'button', class: 'btn btn-secondary', 'data-testid': 'outbox-send',
    onclick: async () => { sendNow.disabled = true; try { await ctx.flushOutbox(); } finally { sendNow.disabled = false; } },
  }, icon('send'), h('span', {}, t('outbox.send_now')));

  const renderOutbox = async () => {
    let items = [];
    try { items = await listOutbox(); } catch (err) { items = []; }
    if (!ctx.isCurrent()) return;
    const pending = items.filter((i) => i.status !== 'rejected').length;
    outboxSummary.textContent = items.length ? t('outbox.summary', { n: pending }) : t('outbox.empty');
    sendNow.hidden = pending === 0;
    sendNow.disabled = !navigator.onLine;   // sending needs a connection; it also happens automatically
    outboxList.replaceChildren(...items.map((item) => outboxItem(item, fields, async () => {
      if (window.confirm(t('outbox.confirm_delete'))) {
        await deleteItem(item.client_id);
        await ctx.refreshOutbox();
      }
    })));
  };
  const onOutbox = () => { renderOutbox(); };
  window.addEventListener('agroduet:outbox', onOutbox);
  ctx.onCleanup(() => window.removeEventListener('agroduet:outbox', onOutbox));

  main.replaceChildren(h('div', { class: 'view view-scout' },
    h('h1', { id: 'scout-title', tabindex: '-1' }, icon('scouting', { size: 26 }), h('span', {}, t('scout.title'))),
    h('p', { class: 'muted' }, t('scout.intro')),
    form,
    h('section', { class: 'panel', 'aria-labelledby': 'outbox-title', 'data-testid': 'outbox-panel' },
      h('h2', { id: 'outbox-title' }, icon('send'), h('span', {}, t('outbox.title'))),
      outboxSummary,
      outboxList,
      sendNow)));
  await renderOutbox();
}

function outboxItem(item, fields, onDelete) {
  const obs = item.body || {};
  const field = fields.find((f) => f.id === obs.field_id);
  const what = obs.kind === 'disease' && obs.disease ? `${t('obs.disease')}: ${t(`disease.${obs.disease}`)}` : t(`obs.${obs.kind}`);
  const facts = [
    obs.severity !== undefined ? `${t('scout.severity')} ${obs.severity}` : null,
    obs.zadoks !== undefined ? t('gs.zadoks', { z: obs.zadoks }) : null,
    fmtDateTime(obs.observed_at),
  ].filter(Boolean);
  const statusText = item.status === 'rejected' ? t('outbox.rejected') : t('outbox.pending');
  return h('li', { class: `outbox-item status-${item.status}`, 'data-testid': 'outbox-item', 'data-client-id': item.client_id },
    h('div', {},
      h('strong', {}, field ? field.name : obs.field_id), h('span', {}, ` – ${what}`),
      h('p', { class: 'small muted' }, facts.join(' · ')),
      h('p', { class: 'small' },
        h('span', { class: `chip ${item.status === 'rejected' ? 'chip-error' : 'chip-pending'}` },
          icon(item.status === 'rejected' ? 'level-high' : 'refresh', { size: 16 }), h('span', {}, statusText)),
        item.attempts ? ` ${t('outbox.attempts', { n: item.attempts })}` : '',
        item.last_error ? ` · ${t('outbox.last_error', { e: item.last_error })}` : '')),
    h('button', { type: 'button', class: 'btn btn-secondary btn-small', onclick: onDelete, 'aria-label': `${t('outbox.delete')} – ${what}` },
      icon('trash', { size: 18 }), h('span', {}, t('outbox.delete'))));
}

/**
 * Current GPS position or null (permission denied, unavailable or timeout).
 * @returns {Promise<GeolocationPosition|null>}
 */
function getPosition() {
  return new Promise((resolve) => {
    if (!navigator.geolocation) { resolve(null); return; }
    navigator.geolocation.getCurrentPosition((pos) => resolve(pos), () => resolve(null),
      { enableHighAccuracy: true, timeout: 10000, maximumAge: 60000 });
  });
}
