// SPDX-License-Identifier: Apache-2.0
/**
 * Economic assessment with the user's own grain price and treatment cost (Settings).
 *
 * API mode: the PWA sends the overrides to the server (`price_eur_t`, `treatment_cost_eur_ha`
 * query parameters of GET /api/v1/fields/{id}/riskcard) and shows the engine's result unchanged.
 * Mock mode (or a server that ignored the overrides): the app rescales the assessment locally,
 * which also works offline:
 *
 *   efficacy  = avoidable_loss_eur_ha / (expected_loss_t_ha * price_eur_t)    (as used by the server)
 *   avoidable = expected_loss_t_ha * efficacy * user_price
 *   net       = avoidable - user_cost
 *
 * Decision rule = the engine's (agroduet/engine/fusion.py `decide`, checked by a test):
 * treat if net > +10 EUR/ha, do not treat if net < -10 EUR/ha, otherwise borderline (scout).
 * @module economics
 */

/** EUR/ha; must equal agroduet.engine.fusion.DECISION_BAND_EUR_HA. */
export const DECISION_BAND_EUR_HA = 10;

/**
 * @typedef {Object} EconomicAssessment  (agroduet/models.py)
 * @property {number} yield_potential_t_ha
 * @property {number} expected_loss_t_ha
 * @property {number} avoidable_loss_eur_ha
 * @property {number} treatment_cost_eur_ha
 * @property {number} net_benefit_eur_ha
 * @property {number} price_eur_t
 * @property {'treat'|'do_not_treat'|'borderline'} decision
 */

/**
 * Decision for a net benefit (same band as the engine).
 * @param {number} net  EUR/ha
 * @returns {'treat'|'do_not_treat'|'borderline'}
 */
export function decide(net) {
  if (net > DECISION_BAND_EUR_HA) return 'treat';
  if (net < -DECISION_BAND_EUR_HA) return 'do_not_treat';
  return 'borderline';
}

/**
 * Implied fungicide efficacy of a server assessment (share of the loss that is avoided).
 * @param {EconomicAssessment} econ
 * @returns {number} 0..1 (0 when not derivable)
 */
export function impliedEfficacy(econ) {
  const denom = Number(econ.expected_loss_t_ha) * Number(econ.price_eur_t);
  if (!(denom > 0)) return 0;
  return Math.min(1, Math.max(0, Number(econ.avoidable_loss_eur_ha) / denom));
}

/**
 * The user's overrides as risk-card query parameters (only valid values).
 * @param {{price: number|null, cost: number|null}} settings
 * @returns {Object<string, number>}
 */
export function overrideParams(settings) {
  const params = {};
  if (settings && Number(settings.price) > 0) params.price_eur_t = Number(settings.price);
  if (settings && settings.cost !== null && settings.cost !== undefined && Number(settings.cost) >= 0) {
    params.treatment_cost_eur_ha = Number(settings.cost);
  }
  return params;
}

/**
 * Assessment to display.
 *  - no overrides: the server's assessment;
 *  - overrides already applied by the server (its price/cost equal the user's): unchanged, `serverCustom`;
 *  - otherwise: recalculated on the device (`recalculated`).
 * @param {EconomicAssessment} econ
 * @param {{price: number|null, cost: number|null}} settings
 * @returns {EconomicAssessment & {recalculated: boolean, serverCustom: boolean, server: EconomicAssessment}}
 */
export function effectiveEconomic(econ, settings) {
  const o = overrideParams(settings);
  const hasPrice = o.price_eur_t !== undefined;
  const hasCost = o.treatment_cost_eur_ha !== undefined;
  if (!hasPrice && !hasCost) return { ...econ, recalculated: false, serverCustom: false, server: econ };
  const sameAsServer = (!hasPrice || Math.abs(o.price_eur_t - Number(econ.price_eur_t)) < 0.005)
    && (!hasCost || Math.abs(o.treatment_cost_eur_ha - Number(econ.treatment_cost_eur_ha)) < 0.005);
  if (sameAsServer) return { ...econ, recalculated: false, serverCustom: true, server: econ };
  const p = hasPrice ? o.price_eur_t : Number(econ.price_eur_t);
  const c = hasCost ? o.treatment_cost_eur_ha : Number(econ.treatment_cost_eur_ha);
  const avoidable = Number(econ.expected_loss_t_ha) * impliedEfficacy(econ) * p;
  const net = avoidable - c;
  return {
    ...econ,
    price_eur_t: p,
    treatment_cost_eur_ha: c,
    avoidable_loss_eur_ha: round2(avoidable),
    net_benefit_eur_ha: round2(net),
    decision: decide(round2(net)),
    recalculated: true,
    serverCustom: false,
    server: econ,
  };
}

/** @param {number} x @returns {number} */
function round2(x) {
  return Math.round(x * 100) / 100;
}
