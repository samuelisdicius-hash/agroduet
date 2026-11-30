// SPDX-License-Identifier: Apache-2.0
/**
 * Settings: language, grain price and fungicide cost overrides, large-text and high-contrast
 * modes, online map tiles, saved-data management and an "about" box. Changes apply immediately.
 * @module views/settingsView
 */
import { h, uid } from '../dom.js';
import { icon } from '../icons.js';
import { t, LANGS, LANG_NAMES, getLang, fmtEur } from '../i18n.js';
import { validNumber } from '../settings.js';
import { DECISION_BAND_EUR_HA } from '../economics.js';

/**
 * Render the settings view.
 * @param {HTMLElement} main
 * @param {any} ctx
 */
export async function renderSettings(main, ctx) {
  const s = ctx.state.settings;
  const status = h('p', { class: 'form-status', role: 'status', 'aria-live': 'polite', 'data-testid': 'settings-status' });
  const saved = () => { status.textContent = t('settings.saved'); };
  const ids = {
    lang: uid('set-lang'), price: uid('set-price'), priceHint: uid('set-price-hint'), cost: uid('set-cost'),
    costHint: uid('set-cost-hint'), large: uid('set-large'), contrast: uid('set-contrast'), tiles: uid('set-tiles'),
    tilesHint: uid('set-tiles-hint'),
  };

  const langSel = h('select', { id: ids.lang, 'data-testid': 'lang-select' },
    LANGS.map((code) => h('option', { value: code, lang: code, selected: code === getLang() }, LANG_NAMES[code])));
  langSel.addEventListener('change', async () => {
    await ctx.setLanguage(langSel.value);
  });

  const numberInput = (id, hintId, value, testid) => h('input', {
    id, type: 'number', inputmode: 'decimal', min: '0', max: '5000', step: '1', value: value === null ? '' : String(value),
    'aria-describedby': hintId, 'data-testid': testid,
  });
  const price = numberInput(ids.price, ids.priceHint, s.price, 'price-input');
  const cost = numberInput(ids.cost, ids.costHint, s.cost, 'cost-input');
  const onNumber = (input, key) => () => {
    const raw = input.value.trim();
    const value = validNumber(raw);
    // a grain price of 0 is meaningless (and rejected by the API); a cost of 0 is allowed
    if (raw !== '' && (value === null || (key === 'price' && value === 0))) {
      input.setAttribute('aria-invalid', 'true');
      status.textContent = t('settings.invalid_number');
      return;
    }
    input.removeAttribute('aria-invalid');
    ctx.updateSettings({ [key]: value });
    saved();
  };
  price.addEventListener('change', onNumber(price, 'price'));
  cost.addEventListener('change', onNumber(cost, 'cost'));

  const checkbox = (id, checked, testid, describedBy) => h('input', {
    id, type: 'checkbox', checked, 'data-testid': testid, 'aria-describedby': describedBy || null,
  });
  const large = checkbox(ids.large, s.largeText, 'large-text');
  const contrast = checkbox(ids.contrast, s.highContrast, 'high-contrast');
  const tiles = checkbox(ids.tiles, s.tiles, 'tiles', ids.tilesHint);
  large.addEventListener('change', () => { ctx.updateSettings({ largeText: large.checked }); saved(); });
  contrast.addEventListener('change', () => { ctx.updateSettings({ highContrast: contrast.checked }); saved(); });
  tiles.addEventListener('change', () => { ctx.updateSettings({ tiles: tiles.checked }); saved(); });

  const clearBtn = h('button', {
    type: 'button', class: 'btn btn-secondary', 'data-testid': 'clear-data',
    onclick: async () => {
      await ctx.clearDataCache();
      status.textContent = t('settings.cleared');
    },
  }, icon('trash'), h('span', {}, t('settings.clear_cache')));

  const about = await ctx.aboutInfo();
  if (!ctx.isCurrent()) return;

  main.replaceChildren(h('div', { class: 'view view-settings' },
    h('h1', { tabindex: '-1' }, icon('sliders', { size: 26 }), h('span', {}, t('settings.title'))),
    h('form', { class: 'panel settings-form', 'data-testid': 'settings-form', onsubmit: (e) => e.preventDefault() },
      h('div', { class: 'form-row' }, h('label', { for: ids.lang }, t('settings.language')), langSel),
      h('h2', {}, icon('euro'), h('span', {}, t('settings.economics'))),
      h('div', { class: 'form-row' }, h('label', { for: ids.price }, t('settings.price')), price,
        h('p', { id: ids.priceHint, class: 'small muted' }, t('settings.price_hint'))),
      h('div', { class: 'form-row' }, h('label', { for: ids.cost }, t('settings.cost')), cost,
        h('p', { id: ids.costHint, class: 'small muted' }, t('settings.cost_hint'))),
      h('p', { class: 'small muted' }, t('settings.band_note', { band: fmtEur(DECISION_BAND_EUR_HA) })),
      h('h2', {}, icon('info'), h('span', {}, t('settings.display'))),
      h('div', { class: 'form-row check-row' }, large, h('label', { for: ids.large }, t('settings.large_text'))),
      h('div', { class: 'form-row check-row' }, contrast, h('label', { for: ids.contrast }, t('settings.high_contrast'))),
      h('div', { class: 'form-row check-row' }, tiles, h('label', { for: ids.tiles }, t('settings.tiles'))),
      h('p', { id: ids.tilesHint, class: 'small muted' }, t('settings.tiles_hint')),
      status),
    h('section', { class: 'panel', 'aria-labelledby': 'data-title' },
      h('h2', { id: 'data-title' }, icon('database'), h('span', {}, t('settings.data'))),
      h('p', { class: 'small muted' }, t('settings.clear_hint')),
      clearBtn),
    h('section', { class: 'panel', 'aria-labelledby': 'about-title', 'data-testid': 'about' },
      h('h2', { id: 'about-title' }, icon('info'), h('span', {}, t('settings.about'))),
      h('dl', { class: 'kv' },
        h('div', { class: 'kv-row' }, h('dt', {}, t('settings.version')), h('dd', {}, about.version)),
        h('div', { class: 'kv-row' }, h('dt', {}, t('settings.mode')), h('dd', {}, ctx.client.mock ? t('settings.mode_mock') : t('settings.mode_api'))),
        h('div', { class: 'kv-row' }, h('dt', {}, t('settings.offline')), h('dd', { 'data-testid': 'sw-status' }, about.sw))),
      h('p', { class: 'small muted' }, t('settings.about_text')))));
}
