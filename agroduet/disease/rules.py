# SPDX-License-Identifier: Apache-2.0
"""Transparent infection-condition rules for cereal diseases (AgroDuet baseline, source
``"agroduet-rules"``). This is **not** the NOSTRADAMUS Module 4 model: M4 outputs (ECoE,
proprietary) are only *consumed* via :mod:`agroduet.disease.m4_adapter` and override these rules in
the engine when available.

Pipeline (hourly -> daily -> score):

1. **Hourly favourable-condition flags** per disease (:func:`hourly_infection_conditions`), using
   the contract's leaf-wetness proxy ``leaf_wet`` = rh >= 90 % or precip >= 0.1 mm (no sensor) and
   a disease-specific air-temperature window.
2. **Daily infection events** (:func:`daily_risk_series`) with one of four transparent rules:
   ``wet_spell`` (a continuous favourable wet spell at least as long as a temperature-dependent
   minimum - rusts, net blotch; the event is dated to the hour at which the running spell first
   meets the minimum, as on the edge node, so every daily value is causal),
   ``splash_wet_window`` (rain-splash plus >= 24 favourable wet hours in
   48 h - septoria), ``humid_day`` (humid, rain-free, mild hours - powdery mildew) and
   ``fhb_window`` (long warm saturated periods - Fusarium head blight).
3. **Daily score 0..1** = growth-stage susceptibility g x (w_E*E + w_F*F + w_R*R) where
   E = 1 - exp(-sum_k exp(-age_k / tau)) over recent infection events (tau ~ latent period, decay),
   F = favourable hours in the last 7 days (10 for FHB) / saturation, R = rain-splash days (FHB:
   rain hours) in the last 7 days / saturation. Levels: low < 0.35 <= moderate < 0.65 <= high.
   Every factor is reported as a :class:`~agroduet.models.Driver` whose weights sum to the score.

Verified sources for thresholds (checked 2026-11-30):

* de Vallavieille-Pope C, Huber L, Leconte M, Goyeau H (1995) Comparative effects of temperature and
  interrupted wet periods on germination, penetration, and infection of *Puccinia recondita* f. sp.
  *tritici* and *P. striiformis* on wheat seedlings. Phytopathology 85:409-415 - minimal continuous
  dew period 4-6 h at optimal temperature (8 degC yellow rust, 15 degC brown rust), >= 16 h at
  sub-optimal temperatures; infection 5-25 degC (brown rust), 5-12 degC (yellow rust).
* Singh RP, Huerta-Espino J, Roelfs AP (2002) The wheat rusts. In: Curtis, Rajaram, Gomez Macpherson
  (eds) Bread Wheat - Improvement and Production. FAO Plant Production and Protection Series 30 -
  leaf rust (leaf-rust epidemiology text) infects with dew periods of <= 3 h at ~20 degC, needs 12 h
  at 10 degC, few infections above 32 or below 2 degC; leaf-rust life-cycle text: spore germination
  to sporulation within 7-10 days at optimum constant temperatures (no primary source given there).
  The chapter gives no comparable figure for stripe (yellow) rust (only winter latent periods of up
  to 118 days, Zadoks 1961), so the yellow-rust decay constant is a pure heuristic. (Correction
  2026-11-30: the 7-10 d figure was previously attributed to Table 13.2 after Roelfs et al. 1992,
  which lists only temperature, light and free-water requirements, and was cited for yellow rust.)
* Gilchrist L, Dubin HJ (2002) Septoria diseases of wheat; Fusarium head blight. Same FAO volume -
  *S. tritici* spores germinate within 12 h, penetration after 24 h of wetness, splash dispersal;
  FHB: 10-30 degC and RH > 95 % for 40-60 h usually enough for spike infection (Ireta 1989).
* Henze M, Beyer M, Klink H, Verreet J-A (2007) Characterizing meteorological scenarios favorable
  for *Septoria tritici* infections in wheat and estimation of latent periods. Plant Disease
  91:1445-1449 - infection cluster mean 13.6 degC, leaf wetness 92 %; latent period ~20 days.
* Beyer M, Marozsak B, Dam D, Parisot O, Pallez-Barthel M, Hoffmann L (2022) Enhancing septoria leaf
  blotch forecasts in winter wheat II: model architecture and validation results (ShIFT). Journal
  of Plant Diseases and Protection 129:45-51, doi:10.1007/s41348-021-00554-8 - rain hours below
  6.5 degC discarded (no epidemic observed below, citing Henze et al. 2007).
* Cunfer BM (2002) Powdery mildew. Same FAO volume - favoured by 10-22 degC; germ-tube growth and
  appressoria greatly reduced below 92 % RH; conidia do not germinate in free water; heavy rain
  slows pustule development; new pustules every 7-10 days at optimum.
* De Wolf ED, Madden LV, Lipps PE (2003) Risk assessment models for wheat Fusarium head blight
  epidemics based on within-season weather data. Phytopathology 93:428-435 - predictors: hours of
  precipitation 7 days before anthesis, hours with 15-30 degC, hours with 15-30 degC and RH >= 90 %
  (windows 7 d before and 10 d from anthesis). Model coefficients are NOT used here.
* Kosiada T (2008) Influence of temperature and daylight length on barley infection by *Pyrenophora
  teres*. Journal of Plant Protection Research 48(1):9-15, doi:10.2478/v10045-008-0002-0 - citing
  Mathre (1982, Compendium of Barley Diseases, APS):
  infection needs high humidity for 10-30 h or longer at 8-33 degC, optimum 15-25 degC.

Everything else - saturation levels, weights, decay constants, growth-stage susceptibility factors,
level thresholds, the 85 % RH canopy proxy for mildew, the 1 mm rain-splash minimum - is a
**heuristic, to be calibrated with DLG/ECoE observations in Sprint 3** (listed per rule in
``DiseaseRule.heuristics``).
"""
from __future__ import annotations

import json
import math
from datetime import date

import numpy as np
import pandas as pd

from .. import config
from ..models import DiseaseRisk, Driver, FieldParcel
# The thresholds are shared with the edge node and live in a dependency-free module (defect D6); they
# are re-exported here unchanged (``rules.RULES``, ``rules.DiseaseRule``, ... keep working).
from .thresholds import (  # noqa: F401 - re-exported public names
    DISEASES_BY_CROP,
    FHB_EVENT_DAY_HOURS,
    FHB_EVENT_T_MAX,
    FHB_EVENT_T_MIN,
    FHB_RH_MIN,
    FHB_SATURATED_HOURS_MIN,
    FHB_WINDOW_HOURS,
    LEAF_WET_RH_MIN,
    LEVEL_THRESHOLDS,
    MILDEW_HUMID_HOURS_MIN,
    MILDEW_RAIN_MAX_MM,
    RULES,
    SEPTORIA_EVENT_DAY_WET_HOURS,
    SEPTORIA_WET_HOURS_MIN,
    SEPTORIA_WET_WINDOW_HOURS,
    SPLASH_MIN_MM,
    SPLASH_MIN_TEMP_C,
    WET_PRECIP_MIN_MM,
    DiseaseRule,
)

DRIVER_KEYS = {
    "driver.infection_events_14d": "model infection events in the last 14 days (count)",
    "driver.leaf_wetness_hours": "wet hours (rh >= 90 % or rain) inside the disease's temperature "
                                 "window, last 7 days (FHB: rh >= 90 % at 15-30 degC, last 10 days)",
    "driver.humid_hours": "powdery mildew: rain-free hours at 10-22 degC with rh >= 85 %, last 7 days",
    "driver.rain_splash_events": "days with >= 1 mm rain above 6.5 degC in the last 7 days "
                                 "(FHB: hours with rain in the last 7 days)",
    "driver.temperature_window": "mean air temperature of the last 7 days (informational, weight 0)",
    "driver.growth_stage_window": "crop-stage susceptibility factor 0..1; weight = score change",
}


# --------------------------------------------------------------------------------------------------
# hourly preparation and flags
# --------------------------------------------------------------------------------------------------
def prepare_hourly(hourly: pd.DataFrame) -> pd.DataFrame:
    """Sort, de-duplicate and reindex hourly weather to complete days; derive ``leaf_wet``.

    Missing hours stay NaN and are treated as *not favourable* (conservative); column ``valid``
    marks hours with temperature and humidity or precipitation.
    """
    if hourly is None or len(hourly) == 0:
        raise ValueError("hourly weather is empty")
    h = hourly.copy()
    h.index = pd.DatetimeIndex(pd.to_datetime(h.index))
    if h.index.tz is not None:
        h.index = h.index.tz_localize(None)
    h = h[~h.index.duplicated(keep="last")].sort_index()
    h.index = h.index.floor("h")
    h = h[~h.index.duplicated(keep="last")]
    full = pd.date_range(h.index.min().normalize(), h.index.max().normalize() + pd.Timedelta(hours=23), freq="h")
    h = h.reindex(full)
    h.index.name = "time"
    for col in ("temp", "rh", "precip"):
        if col not in h.columns:
            h[col] = np.nan
        h[col] = h[col].astype(float)
    derived = ((h["rh"] >= LEAF_WET_RH_MIN) | (h["precip"] >= WET_PRECIP_MIN_MM)).astype(float)
    derived[h["rh"].isna() & h["precip"].isna()] = np.nan
    if "leaf_wet" in h.columns:
        h["leaf_wet"] = h["leaf_wet"].astype(float).fillna(derived)
    else:
        h["leaf_wet"] = derived
    h["valid"] = h["temp"].notna() & (h["rh"].notna() | h["precip"].notna())
    return h


def _in_window(temp: pd.Series, lo: float, hi: float) -> pd.Series:
    return (temp >= lo) & (temp <= hi)


def hourly_flags(h: pd.DataFrame, rule: DiseaseRule) -> pd.Series:
    """0/1 favourable-hour flag for one rule on prepared hourly data."""
    t = h["temp"]
    if rule.hour_mode == "wet":
        flag = (h["leaf_wet"] == 1) & _in_window(t, rule.t_min, rule.t_max)
    elif rule.hour_mode == "humid_dry":
        flag = (_in_window(t, rule.t_min, rule.t_max) & (h["rh"] >= rule.rh_min)
                & (h["precip"].fillna(0.0) < WET_PRECIP_MIN_MM))
    else:  # warm_humid (De Wolf et al. 2003 variable)
        flag = _in_window(t, rule.t_min, rule.t_max) & (h["rh"] >= rule.rh_min)
    return (flag & h["valid"]).astype(int)


def hourly_infection_conditions(hourly: pd.DataFrame) -> pd.DataFrame:
    """Per-disease favourable-condition flags (0/1) for every hour (index = complete hourly range)."""
    h = prepare_hourly(hourly)
    return pd.DataFrame({d: hourly_flags(h, r) for d, r in RULES.items()}, index=h.index)


# --------------------------------------------------------------------------------------------------
# daily events and scores
# --------------------------------------------------------------------------------------------------
def required_hours(rule: DiseaseRule, temp: float) -> float:
    """Temperature-dependent minimum continuous wet duration (piecewise linear in ``spell_need``)."""
    if not rule.spell_need or math.isnan(temp):
        return math.inf
    xs = [p[0] for p in rule.spell_need]
    ys = [p[1] for p in rule.spell_need]
    if temp < xs[0] or temp > xs[-1]:
        return math.inf
    return float(np.interp(temp, xs, ys))


def _spell_events(flag: pd.Series, temp: pd.Series, rule: DiseaseRule, days: pd.DatetimeIndex) -> pd.Series:
    """Daily bool: a continuous favourable spell *first reached* its required duration that day.

    The requirement is evaluated hour by hour with the spell's running mean temperature, and the
    infection event is dated to the hour at which the running duration first meets it - the same rule
    as the edge node (:mod:`agroduet.edge.rules`, ``_spell_step``). The series is therefore causal: the
    event (and the score) of day *d* only uses hours up to the end of *d*; hours appended later (e.g.
    forecast hours of a replay) can never move an event out of *d* (regression fix 2026-11-30: events
    used to be dated to the day the spell ended).
    """
    events = pd.Series(False, index=days)
    if flag.sum() == 0:
        return events
    fav = flag == 1
    run_id = (flag != flag.shift()).cumsum()
    hours = fav.astype(int).groupby(run_id).cumsum()
    tsum = temp.where(fav, 0.0).fillna(0.0).groupby(run_id).cumsum()
    tmean = (tsum / hours.where(hours > 0)).to_numpy(dtype=float)
    need = np.full(len(tmean), np.inf)
    if rule.spell_need:
        xs = np.array([p[0] for p in rule.spell_need], dtype=float)
        ys = np.array([p[1] for p in rule.spell_need], dtype=float)
        inside = np.isfinite(tmean) & (tmean >= xs[0]) & (tmean <= xs[-1])
        need[inside] = np.interp(tmean[inside], xs, ys)
    met = pd.Series(fav.to_numpy() & (hours.to_numpy() >= need), index=flag.index)
    first = met & (met.astype(int).groupby(run_id).cumsum() == 1)
    if first.any():
        hit_days = pd.DatetimeIndex(first.index[first.to_numpy()]).normalize().unique()
        events.loc[events.index.intersection(hit_days)] = True
    return events


def _event_series(h: pd.DataFrame, flag: pd.Series, rule: DiseaseRule, days: pd.DatetimeIndex
                  ) -> tuple[pd.Series, pd.Series]:
    """(daily infection_event bool, daily rain component count) for one rule."""
    precip = h["precip"].fillna(0.0)
    warm_rain = precip.where(h["temp"] > SPLASH_MIN_TEMP_C, 0.0)
    splash_day = (warm_rain.resample("D").sum() >= SPLASH_MIN_MM).reindex(days, fill_value=False)
    if rule.event_mode == "wet_spell":
        events = _spell_events(flag, h["temp"], rule, days)
        rain = splash_day.astype(float)
    elif rule.event_mode == "splash_wet_window":
        # rain-splash on d or d-1, >= 24 favourable wet hours in the 48 h ending on d, and the wet
        # period still active on d (>= 12 h; heuristic, avoids counting one wet day twice)
        wet48 = flag.rolling(SEPTORIA_WET_WINDOW_HOURS, min_periods=1).sum().resample("D").last().reindex(days)
        fav_day = flag.resample("D").sum().reindex(days, fill_value=0)
        splash_2d = splash_day | splash_day.shift(1, fill_value=False)
        events = splash_2d & (wet48 >= SEPTORIA_WET_HOURS_MIN) & (fav_day >= SEPTORIA_EVENT_DAY_WET_HOURS)
        rain = splash_day.astype(float)
    elif rule.event_mode == "humid_day":
        fav_day = flag.resample("D").sum().reindex(days, fill_value=0)
        rain_day = precip.resample("D").sum().reindex(days, fill_value=0.0)
        events = (fav_day >= MILDEW_HUMID_HOURS_MIN) & (rain_day < MILDEW_RAIN_MAX_MM)
        rain = pd.Series(0.0, index=days)
    else:  # fhb_window: Ireta 1989 via FAO - >= 40 h of 10-30 degC & RH > 95 % (or rain) in 72 h
        sat = (_in_window(h["temp"], FHB_EVENT_T_MIN, FHB_EVENT_T_MAX)
               & ((h["rh"] >= FHB_RH_MIN) | (precip >= WET_PRECIP_MIN_MM)) & h["valid"]).astype(int)
        sat72 = sat.rolling(FHB_WINDOW_HOURS, min_periods=1).sum().resample("D").last().reindex(days)
        sat_day = sat.resample("D").sum().reindex(days, fill_value=0)
        events = (sat72 >= FHB_SATURATED_HOURS_MIN) & (sat_day >= FHB_EVENT_DAY_HOURS)   # day activity: heuristic
        rain = (precip >= WET_PRECIP_MIN_MM).astype(float).resample("D").sum().reindex(days, fill_value=0.0)
    return events.fillna(False).astype(bool), rain


def _decayed_pressure(events: pd.Series, tau: float, lookback: int) -> pd.Series:
    """E = 1 - exp(-sum_k event[d-k] exp(-k/tau)), k = 0..lookback-1."""
    kernel = np.exp(-np.arange(lookback) / tau)
    x = events.astype(float).to_numpy()
    conv = np.convolve(x, kernel)[: len(x)]
    return pd.Series(1.0 - np.exp(-conv), index=events.index)


def gs_factor(rule: DiseaseRule, zadoks: float) -> float:
    """Growth-stage susceptibility factor (heuristic windows); 0 when the stage is unknown."""
    if zadoks is None or (isinstance(zadoks, float) and math.isnan(zadoks)):
        return 0.0
    z = int(zadoks)
    for lo, hi, w in rule.gs_windows:
        if lo <= z <= hi:
            return w
    return 0.0


def level_for(score: float) -> str:
    """Risk level from score (heuristic thresholds LEVEL_THRESHOLDS)."""
    if score >= LEVEL_THRESHOLDS[1]:
        return "high"
    if score >= LEVEL_THRESHOLDS[0]:
        return "moderate"
    return "low"


def _risk_frame(h: pd.DataFrame, rule: DiseaseRule, zadoks: pd.Series) -> pd.DataFrame:
    days = pd.date_range(h.index.min().normalize(), h.index.max().normalize(), freq="D")
    flag = hourly_flags(h, rule)
    events, rain = _event_series(h, flag, rule, days)
    fav = flag.resample("D").sum().reindex(days, fill_value=0).rolling(rule.fav_window_days, min_periods=1).sum()
    rain_w = rain.rolling(7, min_periods=1).sum()
    e_comp = _decayed_pressure(events, rule.tau_days, rule.lookback_days)
    f_comp = (fav / rule.fav_sat_hours).clip(upper=1.0)
    r_comp = (rain_w / rule.rain_sat).clip(upper=1.0)
    w_e, w_f, w_r = rule.weights
    raw = (w_e * e_comp + w_f * f_comp + w_r * r_comp).clip(0.0, 1.0)
    z = zadoks.copy()
    z.index = pd.DatetimeIndex(pd.to_datetime(z.index)).normalize()
    # carry the last known stage forward for up to 5 days (e.g. daily data lagging behind hourly)
    z = z[~z.index.duplicated(keep="last")].reindex(days).ffill(limit=5)
    g = pd.Series([gs_factor(rule, v) for v in z.to_numpy()], index=days)
    score = (g * raw).clip(0.0, 1.0)
    ev14 = events.astype(int).rolling(14, min_periods=1).sum()
    tmean7 = h["temp"].resample("D").mean().reindex(days).rolling(7, min_periods=1).mean()
    hours_valid = h["valid"].astype(int).resample("D").sum().reindex(days, fill_value=0)
    wet_key = "driver.humid_hours" if rule.hour_mode == "humid_dry" else "driver.leaf_wetness_hours"
    rain_unit = "h" if rule.event_mode == "fhb_window" else "days"
    drivers = []
    for d in days:
        items = [
            {"key": "driver.infection_events_14d", "value": int(ev14[d]), "unit": "events",
             "weight": round(float(w_e * e_comp[d]), 4)},
            {"key": wet_key, "value": float(fav[d]), "unit": "h", "weight": round(float(w_f * f_comp[d]), 4)},
        ]
        if w_r > 0:
            items.append({"key": "driver.rain_splash_events", "value": float(rain_w[d]), "unit": rain_unit,
                          "weight": round(float(w_r * r_comp[d]), 4)})
        t7 = tmean7[d]
        items.append({"key": "driver.temperature_window", "value": None if pd.isna(t7) else round(float(t7), 1),
                      "unit": "degC", "weight": 0.0})
        items.append({"key": "driver.growth_stage_window", "value": float(g[d]), "unit": "factor",
                      "weight": round(float(score[d] - raw[d]), 4)})
        drivers.append(json.dumps(items))
    return pd.DataFrame({
        "score": score.round(4), "level": [level_for(s) for s in score], "infection_event": events,
        "drivers": drivers, "raw_score": raw.round(4), "gs_factor": g, "zadoks": z,
        "events_14d": ev14.astype(int), "favourable_hours": fav, "rain_component": rain_w,
        "hours_valid": hours_valid,
    }, index=pd.DatetimeIndex(days, name="date"))


def daily_risk_series(crop: str, hourly: pd.DataFrame, daily: pd.DataFrame | None,
                      zadoks: pd.Series) -> dict[str, pd.DataFrame]:
    """Daily risk per disease of ``crop``.

    Returns ``{disease: DataFrame}`` indexed by ``date`` with columns ``score`` (0..1), ``level``,
    ``infection_event`` (bool) and ``drivers`` (JSON list of driver dicts) plus diagnostic columns
    (``raw_score``, ``gs_factor``, ``zadoks``, ``events_14d``, ``favourable_hours``,
    ``rain_component``, ``hours_valid``). ``zadoks`` is the daily growth-stage series
    (:func:`agroduet.disease.phenology.growth_stage_series`); days without a stage get factor 0.
    ``daily`` is accepted for contract compatibility and is not needed by the hourly rules.
    """
    del daily  # rules are hourly-based; kept in the signature for the module contract
    h = prepare_hourly(hourly)
    return {d: _risk_frame(h, RULES[d], zadoks) for d in DISEASES_BY_CROP.get(crop, [])}


# --------------------------------------------------------------------------------------------------
# field-level entry point
# --------------------------------------------------------------------------------------------------
def _merge_hourly(hist: pd.DataFrame, fc: pd.DataFrame | None) -> pd.DataFrame:
    h = hist.copy()
    h.index = pd.DatetimeIndex(pd.to_datetime(h.index))
    if fc is None or len(fc) == 0:
        return h
    f = fc.copy()
    f.index = pd.DatetimeIndex(pd.to_datetime(f.index))
    f = f[f.index > h.index.max()]
    return pd.concat([h, f]).sort_index()


def _daily_from_hourly(h: pd.DataFrame) -> pd.DataFrame:
    g = h["temp"].resample("D")
    return pd.DataFrame({"tmin": g.min(), "tmax": g.max(), "tmean": g.mean()})


def disease_risks(field: FieldParcel, on: date, hourly_hist: pd.DataFrame, daily_hist: pd.DataFrame,
                  hourly_fc: pd.DataFrame | None = None, *, zadoks: pd.Series | None = None,
                  forecast_days: int = 3) -> list[DiseaseRisk]:
    """Rule-based disease risks for ``field`` on ``on`` (source ``"agroduet-rules"``).

    ``hourly_hist`` must reach at least into the 7 days before ``on`` (ideally 4+ weeks for the
    event history); ``hourly_fc`` (optional) supplies ``forecast_scores`` for the next
    ``forecast_days`` days (only fully covered days, >= 18 valid hours). ``daily_hist`` (from sowing)
    drives the phenology unless a precomputed daily ``zadoks`` series is passed.
    """
    from . import phenology as ph  # local import keeps module import light

    diseases = DISEASES_BY_CROP.get(field.crop, [])
    if not diseases:
        return []
    hourly = _merge_hourly(hourly_hist, hourly_fc)
    on_ts = pd.Timestamp(on)
    lookback = max(r.lookback_days for r in RULES.values()) + 14
    hourly = hourly[(hourly.index >= on_ts - pd.Timedelta(days=lookback))
                    & (hourly.index < on_ts + pd.Timedelta(days=forecast_days + 1))]
    if hourly.empty or not (hourly.index < on_ts + pd.Timedelta(days=1)).any() \
            or hourly[hourly.index < on_ts + pd.Timedelta(days=1)].index.max() < on_ts - pd.Timedelta(days=7):
        raise ValueError(f"no hourly weather within the 7 days before {on}")
    if zadoks is None:
        site = config.SITES.get(field.site_id)
        lat = site.lat if site is not None else None
        sowing = ph.season_sowing_date(field, on)
        daily = daily_hist.copy()
        daily.index = pd.DatetimeIndex(pd.to_datetime(daily.index)).normalize()
        if hourly_fc is not None and len(hourly_fc):
            extra = _daily_from_hourly(_merge_hourly(hourly_fc, None))
            extra = extra[extra.index > daily.index.max()]
            daily = pd.concat([daily, extra])
        zadoks = ph.growth_stage_series(field.crop, sowing, daily, lat=lat)
    frames = daily_risk_series(field.crop, hourly, None, zadoks)
    risks: list[DiseaseRisk] = []
    for disease in diseases:
        df = frames[disease]
        if on_ts not in df.index:
            raise ValueError(f"no risk computed for {on}")
        row = df.loc[on_ts]
        fc_scores: list[float] = []
        for k in range(1, forecast_days + 1):
            d = on_ts + pd.Timedelta(days=k)
            if hourly_fc is None or d not in df.index or df.at[d, "hours_valid"] < 18:
                break
            fc_scores.append(round(float(df.at[d, "score"]), 3))
        drivers = [Driver(key=i["key"], value=float(i["value"]) if i["value"] is not None else float("nan"),
                          unit=i["unit"], weight=i["weight"], source="agroduet-rules")
                   for i in json.loads(row["drivers"])]
        drivers = [dr for dr in drivers if not math.isnan(dr.value)]
        score = float(min(max(row["score"], 0.0), 1.0))
        risks.append(DiseaseRisk(
            disease=disease, date=on, score=round(score, 3), level=level_for(score),
            infection_events_14d=int(row["events_14d"]), forecast_scores=fc_scores, drivers=drivers,
            source="agroduet-rules",
        ))
    return risks
