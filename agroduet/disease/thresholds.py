# SPDX-License-Identifier: Apache-2.0
"""Infection-condition thresholds shared by the cloud disease rules and the edge node.

Single source of the numbers that :mod:`agroduet.disease.rules` (cloud, daily risk scores) and
:mod:`agroduet.edge.rules` (edge node, local alerts) both use: the per-disease rule table
:data:`RULES`, the crop-disease table :data:`DISEASES_BY_CROP`, the leaf-wetness proxy of the weather
contract, the rain-splash minimum and the event windows of the septoria, powdery-mildew and Fusarium
head blight rules.

The module imports only the standard library (no pandas, no numpy), so the edge node can use the
cloud's thresholds without loading the cloud's data stack (fix of defect D6, 2026-11-30: before, the edge
rule engine imported :mod:`agroduet.disease.rules`, which loads pandas). The values were moved here
unchanged from :mod:`agroduet.disease.rules`; the literature sources of every threshold are cited in
the module docstring of :mod:`agroduet.disease.rules` and in ``DiseaseRule.references``, and the
heuristic choices are listed in ``DiseaseRule.heuristics``.
"""
from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field as dc_field
from typing import Literal

__all__ = [
    "DISEASES_BY_CROP", "DiseaseRule", "FHB_EVENT_DAY_HOURS", "FHB_EVENT_T_MAX", "FHB_EVENT_T_MIN",
    "FHB_RH_MIN", "FHB_SATURATED_HOURS_MIN", "FHB_WINDOW_HOURS", "LEAF_WET_RH_MIN", "LEVEL_THRESHOLDS",
    "MILDEW_HUMID_HOURS_MIN", "MILDEW_RAIN_MAX_MM", "MILDEW_WINDOW_HOURS", "RULES",
    "SEPTORIA_EVENT_DAY_WET_HOURS", "SEPTORIA_WET_HOURS_MIN", "SEPTORIA_WET_WINDOW_HOURS", "SPLASH_MIN_MM",
    "SPLASH_MIN_TEMP_C", "WET_PRECIP_MIN_MM", "interp_hours",
]

DISEASES_BY_CROP: dict[str, list[str]] = {
    "winter_wheat": ["septoria_tritici", "yellow_rust", "brown_rust", "powdery_mildew", "fusarium_head_blight"],
    "winter_barley": ["net_blotch", "yellow_rust", "brown_rust", "powdery_mildew"],
    "spring_barley": ["net_blotch", "yellow_rust", "brown_rust", "powdery_mildew"],
    "grain_maize": [],
}
LEVEL_THRESHOLDS = (0.35, 0.65)          # heuristic: low < 0.35 <= moderate < 0.65 <= high

# --- leaf-wetness proxy of the weather contract (no leaf-wetness sensor) ---------------------------
LEAF_WET_RH_MIN = 90.0                    # % relative humidity: "wet" hour / slot
WET_PRECIP_MIN_MM = 0.1                   # mm in the hour / slot: "rain" (also wet)

# --- rain splash (septoria, net blotch rain component) ---------------------------------------------
SPLASH_MIN_MM = 1.0                       # heuristic (ERA5 drizzle filter)
SPLASH_MIN_TEMP_C = 6.5                   # Beyer et al. 2022 (ShIFT) / Henze et al. 2007

# --- event windows (cloud: calendar days and trailing hours; edge: trailing windows) ---------------
# septoria (splash_wet_window): >= 24 favourable wet hours in the 48 h ending on the event day, rain
# splash on the day or the day before, and the wet period still active on the event day (cloud only)
SEPTORIA_WET_HOURS_MIN = 24.0
SEPTORIA_WET_WINDOW_HOURS = 48
SEPTORIA_EVENT_DAY_WET_HOURS = 12.0       # heuristic (cloud daily rule; avoids counting one wet day twice)
# powdery mildew (humid_day): >= 6 humid, rain-free hours and < 5 mm rain per day (edge: trailing 24 h)
MILDEW_HUMID_HOURS_MIN = 6.0
MILDEW_RAIN_MAX_MM = 5.0
MILDEW_WINDOW_HOURS = 24
# Fusarium head blight (fhb_window): Ireta 1989 via Gilchrist & Dubin 2002 (FAO) - >= 40 h of 10-30 degC
# with RH >= 95 % (or rain) within 72 h
FHB_EVENT_T_MIN = 10.0
FHB_EVENT_T_MAX = 30.0
FHB_RH_MIN = 95.0
FHB_SATURATED_HOURS_MIN = 40.0
FHB_WINDOW_HOURS = 72
FHB_EVENT_DAY_HOURS = 12.0                # heuristic (cloud daily rule: day-activity condition)


@dataclass(frozen=True)
class DiseaseRule:
    """Parameters of one disease rule (see the :mod:`agroduet.disease.rules` docstring for sources)."""

    disease: str
    hour_mode: Literal["wet", "humid_dry", "warm_humid"]
    event_mode: Literal["wet_spell", "splash_wet_window", "humid_day", "fhb_window"]
    t_min: float
    t_max: float
    rh_min: float = 90.0                                  # humid_dry / warm_humid modes
    spell_need: tuple[tuple[float, float], ...] = ()   # (degC, required continuous hours)
    tau_days: float = 7.0
    lookback_days: int = 21
    fav_window_days: int = 7
    fav_sat_hours: float = 36.0
    rain_sat: float = 3.0
    weights: tuple[float, float, float] = (0.65, 0.35, 0.0)   # events, favourable hours, rain
    gs_windows: tuple[tuple[int, int, float], ...] = ()
    references: tuple[str, ...] = ()
    heuristics: tuple[str, ...] = dc_field(default_factory=tuple)


RULES: dict[str, DiseaseRule] = {
    "septoria_tritici": DiseaseRule(
        disease="septoria_tritici", hour_mode="wet", event_mode="splash_wet_window",
        t_min=6.5, t_max=25.0, tau_days=10.0, lookback_days=28, fav_sat_hours=72.0, rain_sat=3.0,
        weights=(0.6, 0.25, 0.15),
        gs_windows=((0, 29, 0.3), (30, 39, 0.8), (40, 75, 1.0), (76, 83, 0.5), (84, 99, 0.0)),
        references=("Gilchrist & Dubin 2002 (FAO): penetration after 24 h wetness, rain-splash",
                    "Henze et al. 2007: infection at ~13.6 degC / 92 % leaf wetness, latent ~20 d",
                    "Beyer et al. 2022 (ShIFT): rain hours below 6.5 degC discarded"),
        heuristics=("upper temperature 25 degC", "rain-splash day >= 1 mm", ">= 12 wet h on the event day",
                    "tau = 10 d (half latent period)",
                    "saturation 72 favourable h / 7 d", "weights 0.6/0.25/0.15", "growth-stage factors"),
    ),
    "yellow_rust": DiseaseRule(
        disease="yellow_rust", hour_mode="wet", event_mode="wet_spell", t_min=5.0, t_max=12.0,
        spell_need=((5.0, 16.0), (8.0, 6.0), (12.0, 16.0)), tau_days=7.0, lookback_days=21,
        fav_sat_hours=36.0, weights=(0.65, 0.35, 0.0),
        gs_windows=((0, 29, 0.5), (30, 69, 1.0), (70, 77, 0.5), (78, 99, 0.0)),
        references=("de Vallavieille-Pope et al. 1995: 5-12 degC, dew >= 4-6 h at 8 degC, >= 16 h sub-optimal",),
        heuristics=("linear interpolation of required dew hours",
                    "tau = 7 d (pure heuristic: no verified latent-period figure for yellow rust used)",
                    "saturation 36 h / 7 d", "weights 0.65/0.35", "growth-stage factors",
                    "inoculum presence not modelled"),
    ),
    "brown_rust": DiseaseRule(
        disease="brown_rust", hour_mode="wet", event_mode="wet_spell", t_min=5.0, t_max=25.0,
        spell_need=((5.0, 16.0), (10.0, 12.0), (15.0, 6.0), (20.0, 4.0), (25.0, 16.0)),
        tau_days=7.0, lookback_days=21, fav_sat_hours=36.0, weights=(0.65, 0.35, 0.0),
        gs_windows=((0, 29, 0.2), (30, 37, 0.6), (38, 75, 1.0), (76, 83, 0.4), (84, 99, 0.0)),
        references=("de Vallavieille-Pope et al. 1995: 5-25 degC, dew >= 4-6 h at 15 degC, >= 16 h sub-optimal",
                    "Singh et al. 2002 (FAO): <= 3 h dew at ~20 degC, 12 h at 10 degC",
                    "Singh et al. 2002 (FAO, leaf-rust life cycle): germination to sporulation 7-10 d at "
                    "optimum constant temperatures"),
        heuristics=("required dew 4 h at 20 degC and 16 h at 25 degC (interpolated)",
                    "tau = 7 d (heuristic, within the 7-10 d leaf-rust cycle)",
                    "saturation 36 h / 7 d", "weights 0.65/0.35", "growth-stage factors",
                    "P. hordei (barley) assumed to behave like P. triticina", "inoculum not modelled"),
    ),
    "powdery_mildew": DiseaseRule(
        disease="powdery_mildew", hour_mode="humid_dry", event_mode="humid_day", t_min=10.0, t_max=22.0,
        rh_min=85.0, tau_days=7.0, lookback_days=21, fav_sat_hours=28.0, weights=(0.6, 0.4, 0.0),
        gs_windows=((0, 20, 0.2), (21, 29, 0.5), (30, 61, 1.0), (62, 75, 0.5), (76, 99, 0.0)),
        references=("Cunfer 2002 (FAO): favoured by 10-22 degC, no germination in free water, "
                    "reduced below 92 % RH, heavy rain slows development, 7-10 d cycles",),
        heuristics=("rh >= 85 % at 2 m as canopy-humidity proxy (literature: < 92 % at the leaf limits "
                    "germ-tube growth)", "event = >= 6 favourable h and < 5 mm rain/day",
                    "tau = 7 d", "saturation 28 h / 7 d", "weights 0.6/0.4", "growth-stage factors"),
    ),
    "fusarium_head_blight": DiseaseRule(
        disease="fusarium_head_blight", hour_mode="warm_humid", event_mode="fhb_window",
        t_min=15.0, t_max=30.0, tau_days=5.0, lookback_days=14, fav_window_days=10,
        fav_sat_hours=72.0, rain_sat=24.0, weights=(0.3, 0.4, 0.3),
        gs_windows=((0, 54, 0.0), (55, 59, 0.5), (60, 69, 1.0), (70, 71, 0.5), (72, 99, 0.0)),
        references=("De Wolf et al. 2003: hours 15-30 degC & RH >= 90 %, rain hours 7 d pre-anthesis",
                    "Gilchrist & Dubin 2002 (FAO) citing Ireta 1989: 10-30 degC & RH > 95 % for 40-60 h"),
        heuristics=("rain hours counted as saturated", ">= 12 saturated h on the event day",
                    "saturation 72 h / 10 d and 24 rain h / 7 d",
                    "tau = 5 d", "weights 0.3/0.4/0.3", "susceptibility GS55-71 only",
                    "De Wolf model coefficients not used"),
    ),
    "net_blotch": DiseaseRule(
        disease="net_blotch", hour_mode="wet", event_mode="wet_spell", t_min=8.0, t_max=33.0,
        spell_need=((8.0, 30.0), (15.0, 10.0), (25.0, 10.0), (33.0, 30.0)), tau_days=7.0,
        lookback_days=21, fav_sat_hours=48.0, rain_sat=3.0, weights=(0.6, 0.25, 0.15),
        gs_windows=((0, 20, 0.3), (21, 29, 0.6), (30, 69, 1.0), (70, 77, 0.5), (78, 99, 0.0)),
        references=("Mathre 1982 via Kosiada 2008: 10-30 h high humidity at 8-33 degC, optimum 15-25 degC",),
        heuristics=("continuous spell required", "rain-splash component", "tau = 7 d",
                    "saturation 48 h / 7 d", "weights 0.6/0.25/0.15", "growth-stage factors"),
    ),
}


def interp_hours(points: Sequence[tuple[float, float]], temp: float) -> float:
    """Required continuous wet hours at ``temp``: piecewise-linear interpolation in ``points``
    (``(degC, hours)``, increasing temperatures); ``inf`` outside the table or for NaN.

    Pure Python, same arithmetic as ``numpy.interp`` inside the table (``slope * (x - x_j) + y_j``, the
    exact table value at a node), so the edge node needs no numpy; a test checks equality with
    ``numpy.interp`` on a dense temperature grid.
    """
    if not points or math.isnan(temp):
        return math.inf
    xs = [float(p[0]) for p in points]
    ys = [float(p[1]) for p in points]
    if temp < xs[0] or temp > xs[-1]:
        return math.inf
    if temp == xs[-1]:
        return ys[-1]
    j = 0
    while j + 1 < len(xs) and xs[j + 1] <= temp:
        j += 1
    if temp == xs[j]:
        return ys[j]
    slope = (ys[j + 1] - ys[j]) / (xs[j + 1] - xs[j])
    return slope * (temp - xs[j]) + ys[j]
