# SPDX-License-Identifier: Apache-2.0
"""AgroDuet fusion engine: drought status x disease risk x economics -> one field risk card.

:func:`build_risk_card` (Tier B, cloud) runs this pipeline for one field and one day:

1. weather (B1, :mod:`agroduet.data.weather`) - daily history since 1991 (SPI / percentile
   climatology; for replays before 2021 the whole 1991-2020 reference period, see
   :func:`reference_frame`), ~30 days of hourly history, daily and hourly forecasts;
2. Sentinel-2 NDVI from the NOSTRADAMUS Data Cube (B3, :mod:`agroduet.data.eo_backends`): B3's on-disk
   cache or committed fixture by default, live COG reads opt-in (see :func:`load_ndvi`);
3. growth stage (B2 phenology), drought status (B1 indicators, or the NOSTRADAMUS M1 CDI class when
   supplied), disease risks (B2 rules, overridden per disease by NOSTRADAMUS M4 scores when supplied);
4. **cross-domain fusion** (this module) - drought lowers the attainable yield
   (:func:`yield_potential`), the attainable yield scales the avoidable disease loss and therefore
   the economic threshold of every fungicide decision (:func:`economic_assessment`); drought also
   drives irrigation advice on irrigated plots and gates nitrogen top-dressing;
5. explainable recommendations (i18n key + parameters + drivers + data sources + limitations),
   rendered in EN/DE/LT/EL by :mod:`agroduet.engine.explain`.

Replay mode (``on`` before today, used for lab validation and demos): only observations up to ``on``
are used as history; the "forecast" is the observed weather of the following days (perfect-forecast
assumption, limitation ``limit.replay_perfect_forecast``).

Status of the parameters (honesty statement)
--------------------------------------------
* ``MAX_LOSS_FRACTION`` = ``LOSS_SCALING`` (0.6, heuristic) x upper yield loss reported for severe
  epidemics in verified sources (:data:`LOSS_REFERENCES`, checked 2026-11-30). The scaling factor,
  the convex risk-to-loss function ``f(score) = score ** 2`` and the growth-stage sensitivity curves
  are **heuristics, to be calibrated with DLG/ECoE observations in Sprint 3**. The fusarium curve is
  centred on flowering because infection "occurs mostly during the flowering period" (Gilchrist &
  Dubin 2002, FAO); the exact ramp values are heuristic.
* Drought yield factor: ``1 - CDI_YIELD_PENALTY[class] x stage weight``. The class penalties are
  **heuristic, to be calibrated with DLG/ECoE observations in Sprint 3**; the stage weights are the
  FAO-33 yield response factors Ky of winter wheat by growth period (vegetative 0.20, flowering 0.60,
  yield formation 0.50) as reproduced in FAO Irrigation and Drainage Paper 66, Table 2 (Smith &
  Steduto 2012), normalised to flowering = 1; the mapping of Zadoks codes to those periods is heuristic.
* Irrigation: readily available water ``RAW = p x TAW`` with ``p = 0.55`` (FAO-56, Allen et al. 1998,
  Eq. 83 and Table 22 for wheat and barley). Trigger (rain < 10 mm in 3 days), refill target (80 % of
  TAW), the 5 mm rounding, the maximum depth of one application (30 mm) and the minimum interval of
  3 days between two advices are heuristics, to be calibrated in Sprint 3. Applied irrigation cannot be
  logged yet, so for irrigated plots the FAO-56 water balance assumes that every earlier AgroDuet advice
  was applied in full on the following day (:func:`assumed_irrigation`, limitation
  ``limit.irrigation_assumed_applied``); a logged irrigation series can be passed instead
  (``build_risk_card(..., irrigation_log=...)``). The drought penalty on the attainable yield of an
  irrigated plot is waived only while that modelled root zone is not water-stressed (Ks = 1).
* Nitrogen timing (GS 30-39, soil-moisture percentile < 20 and < 5 mm rain in 5 days -> delay
  top-dressing) is a heuristic, to be calibrated in Sprint 3.
* Confidence = data completeness x agreement (rules vs. M4; indicators vs. M1); the single-source
  agreement value 0.8 and the completeness weights are heuristics.
* Prices, costs and efficacy are documented defaults in :mod:`agroduet.config` (price and cost
  user-adjustable in the PWA, efficacy only through the API); each defaulted parameter is named in the
  limitations. The expected yield of each demo field (``FieldParcel.expected_yield_t_ha``) is an
  assumption, not a measured value (``limit.expected_yield_assumption``).
"""
from __future__ import annotations

import importlib
import inspect
import logging
import math
import os
from dataclasses import dataclass, field as dc_field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping, Sequence, get_args

import numpy as np
import pandas as pd

from .. import __version__, config
from ..models import (
    DataSourceRef,
    DiseaseId,
    DiseaseRisk,
    Driver,
    DroughtClass,
    DroughtStatus,
    EconomicAssessment,
    Explanation,
    FieldParcel,
    GrowthStage,
    Recommendation,
    RiskCard,
)
from . import explain

log = logging.getLogger(__name__)

__all__ = [
    "CDI_YIELD_PENALTY",
    "DECISION_BAND_EUR_HA",
    "DISEASE_IDS",
    "DROUGHT_CLASSES",
    "DataUnavailableError",
    "DependencyUnavailableError",
    "DroughtResult",
    "LOSS_REFERENCES",
    "MAX_LOSS_FRACTION",
    "apply_m1_class",
    "apply_m4_scores",
    "assumed_harvest_end",
    "build_risk_card",
    "crop_harvested",
    "damage_fraction",
    "decide",
    "discover_m1_class",
    "discover_m4_scores",
    "drought_advice_active",
    "drought_overall_level",
    "drought_stage_weight",
    "drought_yield_factor",
    "economic_assessment",
    "field_centroid",
    "level_for_score",
    "load_ndvi",
    "ndvi_contributes",
    "next_sowing_date",
    "no_crop_stage",
    "reference_frame",
    "stage_sensitivity",
    "static_data_sources",
    "today",
    "weather_point",
    "yield_potential",
]

DISEASE_IDS: tuple[str, ...] = get_args(DiseaseId)
DROUGHT_CLASSES: tuple[str, ...] = get_args(DroughtClass)

# ================================================================================================
# Parameters
# ================================================================================================
# --- time windows ---------------------------------------------------------------------------------
CLIMATOLOGY_START = date(1991, 1, 1)   # contract: >= 30 years (1991-2020) for SPI / percentiles
# End of the WMO 1991-2020 reference period that B1 uses for the SPI gamma fit and the soil-moisture
# percentiles (agroduet.drought CALIB_END / CLIM_YEARS). Replays before 2021 still receive the whole
# reference period (B1 only uses observations up to the replay date for indicator values); such cards
# carry the limitation ``limit.replay_reference_period``.
REFERENCE_PERIOD_END = date(2020, 12, 31)
HOURLY_LOOKBACK_DAYS = 30              # hourly history handed to the disease rules
FORECAST_DAYS_DAILY = 7
FORECAST_DAYS_HOURLY = 3
# Sentinel-2 L2A (s2_l2a) in the NOSTRADAMUS Germany Data Cube starts in January 2020 (platform facts
# checked by B3 on 2026-11-30); the NDVI anomaly reference is built from whole years since then.
EO_ARCHIVE_START = date(2020, 1, 1)
EO_MAX_CLOUD = 40.0                    # scene cloud filter of B3's validated 2020-2024 run (heuristic)
# B2 calibrated the phenology thresholds on DWD observations within 50 km of Bernburg; elsewhere the
# growth stage is applied without validation (limitation ``limit.phenology_not_validated_site``).
PHENOLOGY_CALIBRATION_SITES = frozenset({"dlg-bernburg"})
LIVE_CARD_VALIDITY = timedelta(hours=24)
REPLAY_CARD_VALIDITY = timedelta(days=30)

# --- between harvest and the next sowing (risk card and time series) -------------------------------
# Harvest and sowing dates are not recorded yet. Once the season's crop has been ripe (Zadoks 92) for
# more than POST_RIPE_DAYS days it is assumed harvested, and until the next sowing date of the field the
# card reports "no crop" (NO_CROP_LABEL_KEY; Zadoks 00 = the next crop is still a dry seed) while the time
# series shows no stage (``null``). Same rule in both (fix of defect D3, 2026-11-30).
RIPE_ZADOKS = 92                  # Zadoks 92: grain hard, ripe for harvest (end point of the B2 phenology)
POST_RIPE_DAYS = 14               # heuristic: harvest assumed this many days after full ripeness
NO_CROP_ZADOKS = 0
NO_CROP_LABEL_KEY = "gs.no_crop"

# --- economics ------------------------------------------------------------------------------------
DECISION_BAND_EUR_HA = 10.0   # task specification: treat if net > +10, do not treat if net < -10
LOSS_SCALING = 0.6            # heuristic: share of the reported severe-epidemic loss reached at score 1
DAMAGE_EXPONENT = 2.0         # heuristic: convex risk-to-loss function f(score) = score ** 2
DEFAULT_MAX_LOSS_FRACTION = 0.15  # heuristic fallback for a disease without a verified reference
FUNGICIDE_WINDOW_DAYS = 3     # heuristic action window (= hourly forecast horizon)
SCOUTING_WINDOW_DAYS = 2      # heuristic


@dataclass(frozen=True)
class LossReference:
    """Upper yield loss (fraction) reported for severe epidemics in a verified source."""

    reported_upper_loss: float
    citation: str
    url: str


# All sources below were opened and the quoted figures checked on 2026-11-30.
LOSS_REFERENCES: dict[str, LossReference] = {
    "septoria_tritici": LossReference(
        0.50,
        "Fones, H. & Gurr, S. (2015). The impact of Septoria tritici Blotch disease on wheat: An EU "
        "perspective. Fungal Genetics and Biology 79: 3-7 ('losses of up to 50% of yield' in severe "
        "epidemics on susceptible cultivars; ~20 % average UK loss on susceptible varieties). Gilchrist, L. "
        "& Dubin, H.J. (2002) in FAO Bread Wheat (PPP Series 30) report 31-53 %.",
        "https://doi.org/10.1016/j.fgb.2015.04.004",
    ),
    "yellow_rust": LossReference(
        0.50,
        "Singh, R.P., Huerta-Espino, J. & Roelfs, A.P. (2002). The wheat rusts. In: Curtis, B.C., "
        "Rajaram, S. & Gomez Macpherson, H. (eds.) Bread Wheat - Improvement and Production. FAO Plant "
        "Production and Protection Series No. 30, Rome (stripe rust: 'Losses can be severe (50 percent)'; "
        "100 percent in extreme situations).",
        "https://www.fao.org/4/y4011e/y4011e0g.htm",
    ),
    "brown_rust": LossReference(
        0.30,
        "Singh, R.P., Huerta-Espino, J. & Roelfs, A.P. (2002), ibid. (leaf rust: usually less than "
        "10 percent, 'but can be severe (30 percent or more)'). Wheat values also used for barley "
        "brown rust (assumption).",
        "https://www.fao.org/4/y4011e/y4011e0g.htm",
    ),
    "powdery_mildew": LossReference(
        0.40,
        "Cunfer, B.M. (2002). Powdery mildew. In: Bread Wheat - Improvement and Production. FAO Plant "
        "Production and Protection Series No. 30 ('Yield reduction may be as high as 40 percent'). "
        "Wheat value also used for barley (assumption).",
        "https://www.fao.org/4/y4011e/y4011e0l.htm",
    ),
    "fusarium_head_blight": LossReference(
        0.50,
        "Gilchrist, L. & Dubin, H.J. (2002). Fusarium head blight. In: Bread Wheat - Improvement and "
        "Production. FAO Plant Production and Protection Series No. 30 (losses 'may be as high as 50 "
        "percent'; 'Invasion occurs mostly during the flowering period'). Yield only - mycotoxins not valued.",
        "https://www.fao.org/4/y4011e/y4011e0j.htm",
    ),
    "net_blotch": LossReference(
        0.40,
        "Backes, A., Guerriero, G., Ait Barka, E. & Jacquard, C. (2021). Pyrenophora teres: Taxonomy, "
        "Morphology, Interaction With Barley, and Mode of Control. Frontiers in Plant Science 12: 614951 "
        "(net blotch 'reduces the yield by up to 40%').",
        "https://doi.org/10.3389/fpls.2021.614951",
    ),
}
MAX_LOSS_FRACTION: dict[str, float] = {
    d: round(LOSS_SCALING * ref.reported_upper_loss, 3) for d, ref in LOSS_REFERENCES.items()
}

# Growth-stage sensitivity of yield to disease (piecewise linear in Zadoks code). HEURISTIC, to be
# calibrated with DLG/ECoE observations in Sprint 3. Foliar diseases: highest while the top three
# leaves emerge and stay green (GS 37-59), lower before stem elongation and during grain filling.
_FOLIAR_STAGE_ANCHORS: tuple[tuple[float, float], ...] = (
    (0, 0.05), (20, 0.10), (29, 0.25), (31, 0.60), (37, 1.00), (59, 1.00), (69, 0.80), (75, 0.40),
    (83, 0.10), (87, 0.00), (99, 0.00),
)
# Fusarium head blight: ears are infected mainly at flowering (Gilchrist & Dubin 2002, FAO); ramps heuristic.
_FHB_STAGE_ANCHORS: tuple[tuple[float, float], ...] = (
    (0, 0.0), (55, 0.0), (59, 0.5), (61, 1.0), (69, 1.0), (71, 0.3), (75, 0.0), (99, 0.0),
)

# --- drought -> attainable yield ------------------------------------------------------------------
# Maximum relative yield reduction assumed when a CDI class persists through the most drought-
# sensitive stage. HEURISTIC, to be calibrated with DLG/ECoE observations in Sprint 3.
CDI_YIELD_PENALTY: dict[str, float] = {
    "normal": 0.00, "watch": 0.05, "warning": 0.15, "alert": 0.30, "partial_recovery": 0.10, "recovery": 0.05,
}
# FAO-33 Ky of winter wheat by growth period, as reproduced in FAO I&D Paper 66 (Smith & Steduto 2012,
# "Yield response to water: the original FAO water production function", Table 2).
KY_WINTER_WHEAT_FAO33: dict[str, float] = {"vegetative": 0.20, "flowering": 0.60, "yield_formation": 0.50}
_KY_MAX = max(KY_WINTER_WHEAT_FAO33.values())
_DROUGHT_STAGE_ANCHORS: tuple[tuple[float, float], ...] = (  # Zadoks -> period mapping is heuristic
    (0, KY_WINTER_WHEAT_FAO33["vegetative"] / _KY_MAX), (45, KY_WINTER_WHEAT_FAO33["vegetative"] / _KY_MAX),
    (55, 1.0), (69, 1.0),
    (73, KY_WINTER_WHEAT_FAO33["yield_formation"] / _KY_MAX), (85, KY_WINTER_WHEAT_FAO33["yield_formation"] / _KY_MAX),
    (89, 0.0), (99, 0.0),
)

# --- irrigation (irrigated plots) ------------------------------------------------------------------
P_DEPLETION_DEFAULT = 0.55          # FAO-56 Table 22 (wheat, barley, maize)
IRRIGATION_RAIN_SKIP_MM = 10.0      # heuristic (task specification): no advice if >= 10 mm in 3 days
IRRIGATION_REFILL_FRACTION = 0.80   # heuristic: refill the root zone to ~80 % of TAW
IRRIGATION_ROUND_MM = 5.0
IRRIGATION_ZADOKS = (10, 87)        # heuristic: from crop establishment until soft dough
IRRIGATION_MIN_TMEAN_C = 5.0        # heuristic: no advice during cold / dormant periods
IRRIGATION_WINDOW_DAYS = 2          # heuristic
IRRIGATION_MAX_APPLICATION_MM = 30.0  # heuristic: depth of one application (sprinkler / hose reel), Sprint 3
IRRIGATION_MIN_INTERVAL_DAYS = IRRIGATION_WINDOW_DAYS + 1  # no new advice while an earlier window is open

# --- nitrogen top-dressing --------------------------------------------------------------------------
NITROGEN_ZADOKS = (30, 39)
NITROGEN_SM_PERCENTILE_MAX = 20.0   # heuristic
NITROGEN_RAIN_MM = 5.0              # heuristic
NITROGEN_RAIN_DAYS = 5
TOPSOIL_SMOOTH_DAYS = 3             # heuristic smoothing of the 0-7 cm layer before the percentile
TOPSOIL_MAX_LAG_DAYS = 10           # same as B1's MAX_DATA_LAG_DAYS

# --- drought scouting prompt -----------------------------------------------------------------------
DROUGHT_SCOUT_CLASSES = frozenset({"warning", "alert"})
DROUGHT_SCOUT_ZADOKS = (21, 87)
DROUGHT_MIN_TMEAN_C = 5.0           # heuristic (as for irrigation): no drought advice while the crop is cold/dormant

# --- confidence --------------------------------------------------------------------------------------
SINGLE_SOURCE_AGREEMENT = 0.8       # heuristic: one uncalibrated model without a cross-check
DISAGREEMENT_LIMIT = 0.3            # |M4 - rules| above this adds limit.m4_rules_disagreement
_CLASS_SEVERITY = {"normal": 0, "recovery": 0, "watch": 1, "partial_recovery": 1, "warning": 2, "alert": 3}

# --- levels -------------------------------------------------------------------------------------------
LEVEL_THRESHOLDS = (0.35, 0.65)     # same heuristic thresholds as agroduet.disease.rules
_LEVEL_RANK = {"low": 0, "moderate": 1, "high": 2}
_DROUGHT_LEVEL = {"normal": "low", "recovery": "low", "watch": "moderate", "partial_recovery": "moderate",
                  "warning": "high", "alert": "high"}
_KIND_ORDER = {"fungicide": 0, "irrigation": 1, "nitrogen_timing": 2, "scouting": 3, "no_fungicide": 4,
               "no_action": 5}
_GS_LABELS: tuple[tuple[int, int, str], ...] = (   # same mapping as agroduet.disease.phenology
    (0, 19, "gs.emergence"), (20, 29, "gs.tillering"), (30, 39, "gs.stem_elongation"), (40, 49, "gs.booting"),
    (50, 59, "gs.heading"), (60, 69, "gs.flowering"), (70, 89, "gs.grain_fill"), (90, 99, "gs.ripening"),
)
# Generic limitation keys of B1 that should accompany every drought-dependent economic decision.
_DROUGHT_QUALITY_LIMITATIONS = frozenset({
    "limitation.short_climatology", "limitation.spi_unavailable", "limitation.soil_moisture_unavailable",
    "limitation.data_lag",
})


# ================================================================================================
# Errors
# ================================================================================================
class DataUnavailableError(RuntimeError):
    """Input data needed for a risk card could not be loaded or computed (API: HTTP 503)."""


class DependencyUnavailableError(DataUnavailableError):
    """A module of another work package (B1-B3) is not importable or lacks a contract function."""


# ================================================================================================
# Static provenance records
# ================================================================================================
_AGRODUET_PROVIDER = "MB Synergius Lab - AgroDuet lab prototype (TRL 4)"
AGRODUET_SOURCES: dict[str, DataSourceRef] = {
    "agroduet-gdd": DataSourceRef(
        id="agroduet-gdd", name="AgroDuet thermal-time phenology (Zadoks growth stage)",
        provider=_AGRODUET_PROVIDER, license="Apache-2.0"),
    "agroduet-indicators": DataSourceRef(
        id="agroduet-indicators",
        name="AgroDuet drought indicators (SPI-1/SPI-3, soil-moisture percentile, NDVI anomaly, FAO-56 bucket)",
        provider=_AGRODUET_PROVIDER, license="Apache-2.0"),
    "agroduet-rules": DataSourceRef(
        id="agroduet-rules", name="AgroDuet baseline infection-condition rules (literature-based heuristics)",
        provider=_AGRODUET_PROVIDER, license="Apache-2.0"),
    "agroduet-economics": DataSourceRef(
        id="agroduet-economics",
        name="AgroDuet economic threshold model (drought-adjusted yield x loss x efficacy x price vs. cost)",
        provider=_AGRODUET_PROVIDER, license="Apache-2.0"),
}
NOSTRADAMUS_M1_SOURCE = DataSourceRef(
    id="nostradamus-m1-cdi", name="NOSTRADAMUS Module 1 - Combined Drought Indicator (CDI) class",
    provider="NOSTRADAMUS project (Horizon Europe)", nostradamus_component="M1")
NOSTRADAMUS_M4_SOURCE = DataSourceRef(
    id="nostradamus-m4-disease-risk", name="NOSTRADAMUS Module 4 - daily 10 m disease-risk rasters",
    provider="NOSTRADAMUS project (Horizon Europe); disease models of ECoE (consumed, not reproduced)",
    nostradamus_component="M4")
NOSTRADAMUS_IOTO_SOURCE = DataSourceRef(
    id="nostradamus-ioto", name="NOSTRADAMUS IoT Observatory (in-situ edge sensor series)",
    provider="NOSTRADAMUS project (Horizon Europe); official Python SDK nostradamus-ioto-sdk (MIT)",
    url=config.IOTO_BASE_URL or None, nostradamus_component="IoT Observatory")
WEATHER_SOURCE_FALLBACK = DataSourceRef(
    id="open-meteo-era5", name="ERA5 / ERA5-Land reanalysis (archive) and weather forecasts via Open-Meteo",
    provider="Open-Meteo.com; reanalysis by ECMWF / Copernicus Climate Change Service (C3S)",
    url="https://open-meteo.com/",
    license="CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/), Open-Meteo.com; contains modified Copernicus Climate Change Service information")


# ================================================================================================
# Small helpers
# ================================================================================================
def today(field: FieldParcel | None = None) -> date:
    """Today's calendar date. Tests monkeypatch this function.

    Without ``field``: the server's local date. With ``field``: the local calendar date at the field's
    site in the fixed local *standard* time of B1's weather contract (``agroduet.data.weather.
    utc_offset_hours``: UTC+1 at DLG, UTC+2 in Cyprus, no daylight-saving time), so "today" flips at the
    same moment as the local days of the weather data, whatever the server's time zone (the container
    runs in UTC). Regression fix 2026-11-30: the API used the server date, which rejected the site's
    current date as "future" for 1-3 hours every night.
    """
    if field is None:
        return date.today()
    lat, lon = weather_point(field)
    try:
        offset_h = int(_resolve("utc_offset_hours", "agroduet.data.weather")(lat, lon))
    except Exception as exc:  # noqa: BLE001 - fall back to the solar time zone of the longitude
        log.debug("utc_offset_hours unavailable: %s", exc)
        offset_h = int(round(lon / 15.0))
    return (_utc_now() + timedelta(hours=offset_h)).date()


def _utc_now() -> datetime:
    """Current time (aware UTC); the clock of :func:`today` (tests monkeypatch it)."""
    return datetime.now(timezone.utc)


def _as_date(value: date | datetime | str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if x < lo else hi if x > hi else x


def _finite(x: Any) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _dedupe(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for it in items:
        if it and it not in seen:
            seen.add(it)
            out.append(it)
    return out


def _resolve(name: str, *modules: str) -> Any:
    """Return attribute ``name`` from the first importable module that defines it."""
    errors: list[str] = []
    for mod in modules:
        try:
            m = importlib.import_module(mod)
        except ImportError as exc:
            errors.append(f"{mod}: {exc}")
            continue
        if hasattr(m, name):
            return getattr(m, name)
        errors.append(f"{mod} has no attribute {name!r}")
    raise DependencyUnavailableError(f"{name} is not available ({'; '.join(errors)})")


def _accepts(fn: Callable[..., Any], kwarg: str) -> bool:
    try:
        return kwarg in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _empty(df: pd.DataFrame | None) -> bool:
    return df is None or len(df) == 0


def _naive_index(index: Any) -> pd.DatetimeIndex:
    idx = pd.DatetimeIndex(pd.to_datetime(index))
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    return idx


def reference_end(on: date) -> date:
    """Last day of daily data handed to the drought indicators: ``max(on, REFERENCE_PERIOD_END)``."""
    return max(on, REFERENCE_PERIOD_END)


def reference_frame(df: pd.DataFrame | None, on: date) -> pd.DataFrame | None:
    """Daily rows up to :func:`reference_end` (``on``, or the end of 1991-2020 for earlier replays).

    B1's indicators fit the SPI and the soil-moisture percentiles on the complete 1991-2020 reference
    period but only use observations up to ``on`` for the values themselves, so this frame keeps the
    replay causal while avoiding a truncated (shorter than 30 years) reference for replays before 2021.
    """
    if _empty(df):
        return None
    cut = pd.Timestamp(reference_end(on)) + pd.Timedelta(days=1)
    out = df.loc[np.asarray(_naive_index(df.index) < cut)]
    return out if len(out) else None


def split_at(df: pd.DataFrame | None, on: date) -> tuple[pd.DataFrame | None, pd.DataFrame | None]:
    """Split a daily or hourly frame into rows up to the end of ``on`` and rows after it."""
    if _empty(df):
        return None, None
    cut = pd.Timestamp(on) + pd.Timedelta(days=1)
    mask = np.asarray(_naive_index(df.index) < cut)
    hist, after = df.loc[mask], df.loc[~mask]
    return (hist if len(hist) else None), (after if len(after) else None)


def window_after(df: pd.DataFrame | None, on: date, days: int) -> pd.DataFrame | None:
    """Rows strictly after day ``on`` and within the following ``days`` calendar days."""
    if _empty(df):
        return None
    idx = _naive_index(df.index)
    start = pd.Timestamp(on) + pd.Timedelta(days=1)
    end = start + pd.Timedelta(days=days)
    out = df.loc[np.asarray((idx >= start) & (idx < end))]
    return out if len(out) else None


def precip_sum(daily_fc: pd.DataFrame | None, on: date, days: int) -> tuple[float | None, int]:
    """Forecast precipitation over the ``days`` days after ``on`` and the number of days covered."""
    win = window_after(daily_fc, on, days)
    if win is None or "precip" not in win.columns:
        return None, 0
    p = pd.to_numeric(win["precip"], errors="coerce").dropna()
    if p.empty:
        return None, 0
    n_days = int(_naive_index(p.index).normalize().nunique())
    return float(p.sum()), min(n_days, days)


def hourly_coverage(df: pd.DataFrame | None, start: pd.Timestamp, end: pd.Timestamp) -> float:
    """Share (0..1) of the hours in ``[start, end)`` with valid temperature and humidity."""
    expected = int((end - start) / pd.Timedelta(hours=1))
    if expected <= 0 or _empty(df):
        return 0.0
    idx = _naive_index(df.index)
    sel = df.loc[np.asarray((idx >= start) & (idx < end))]
    if sel.empty:
        return 0.0
    cols = [c for c in ("temp", "rh") if c in sel.columns]
    valid = sel[cols].notna().all(axis=1) if cols else pd.Series(False, index=sel.index)
    hours = _naive_index(sel.index[valid.to_numpy()]).floor("h").nunique()
    return _clamp(hours / expected)


def mean_temperature(daily: pd.DataFrame | None, on: date, days: int = 7) -> float | None:
    """Mean daily air temperature of the ``days`` days ending on ``on`` (None if unavailable)."""
    if _empty(daily):
        return None
    idx = _naive_index(daily.index)
    sel = daily.loc[np.asarray((idx > pd.Timestamp(on) - pd.Timedelta(days=days)) & (idx <= pd.Timestamp(on)))]
    if sel.empty:
        return None
    if "tmean" in sel.columns:
        t = pd.to_numeric(sel["tmean"], errors="coerce")
    elif {"tmin", "tmax"} <= set(sel.columns):
        t = (pd.to_numeric(sel["tmin"], errors="coerce") + pd.to_numeric(sel["tmax"], errors="coerce")) / 2.0
    else:
        return None
    return _finite(t.mean())


def field_centroid(field: FieldParcel) -> tuple[float, float]:
    """(lat, lon) of the mean vertex of the field polygon (sufficient for ~1 km demo parcels)."""
    geom = field.geometry or {}
    coords = geom.get("coordinates")
    if geom.get("type") == "MultiPolygon" and coords:
        coords = coords[0]
    if not coords or not coords[0]:
        raise ValueError(f"field {field.id} has no polygon coordinates")
    ring = [tuple(p) for p in coords[0]]
    if len(ring) > 1 and ring[0] == ring[-1]:
        ring = ring[:-1]
    lon = float(np.mean([p[0] for p in ring]))
    lat = float(np.mean([p[1] for p in ring]))
    return lat, lon


def weather_point(field: FieldParcel) -> tuple[float, float]:
    """Coordinates used for weather requests: the site (shared cache, ERA5-Land ~9 km grid; all demo
    fields lie within ~1 km of their site), falling back to the field centroid."""
    site = config.SITES.get(field.site_id)
    if site is not None:
        return site.lat, site.lon
    return field_centroid(field)


def gs_label_key(zadoks: int) -> str:
    """Growth-stage label key for a Zadoks code (same mapping as the B2 phenology module)."""
    for lo, hi, key in _GS_LABELS:
        if lo <= zadoks <= hi:
            return key
    return "gs.ripening"


def level_for_score(score: float) -> str:
    """Risk level of a 0..1 score (heuristic thresholds shared with :mod:`agroduet.disease.rules`)."""
    if score >= LEVEL_THRESHOLDS[1]:
        return "high"
    if score >= LEVEL_THRESHOLDS[0]:
        return "moderate"
    return "low"


def default_price(crop: str) -> float:
    """Default grain price (EUR/t) from :mod:`agroduet.config` (documented assumption)."""
    return float(config.PRICE_EUR_T.get(crop, config.PRICE_EUR_T.get("winter_wheat", 200.0)))


def default_treatment_cost() -> float:
    """Default cost of one fungicide pass (product + application, EUR/ha) from :mod:`agroduet.config`."""
    return float(config.FUNGICIDE_COST_EUR_HA + config.APPLICATION_COST_EUR_HA)


# ================================================================================================
# Data providers (thin wrappers around B1/B2/B3; imported lazily; tests monkeypatch them)
# ================================================================================================
def load_daily(lat: float, lon: float, start: date, end: date) -> pd.DataFrame:
    """Daily weather history (B1 ``get_daily``)."""
    return _resolve("get_daily", "agroduet.data.weather")(lat, lon, start, end)


def load_hourly(lat: float, lon: float, start: date, end: date) -> pd.DataFrame:
    """Hourly weather history (B1 ``get_hourly``)."""
    return _resolve("get_hourly", "agroduet.data.weather")(lat, lon, start, end)


def load_forecast_daily(lat: float, lon: float, days: int) -> pd.DataFrame:
    """Daily forecast starting today (B1 ``get_forecast_daily``)."""
    return _resolve("get_forecast_daily", "agroduet.data.weather")(lat, lon, days)


def load_forecast_hourly(lat: float, lon: float, days: int) -> pd.DataFrame:
    """Hourly forecast starting today 00:00 (B1 ``get_forecast_hourly``)."""
    return _resolve("get_forecast_hourly", "agroduet.data.weather")(lat, lon, days)


def weather_source(data: pd.DataFrame | None = None) -> DataSourceRef:
    """Weather provenance record (B1 ``weather_source_ref``), with a static fallback."""
    try:
        fn = _resolve("weather_source_ref", "agroduet.data.weather")
        return fn(data) if (data is not None and _accepts(fn, "data")) else fn()
    except Exception as exc:  # noqa: BLE001 - provenance must never break a risk card
        log.debug("weather_source_ref unavailable: %s", exc)
        return WEATHER_SOURCE_FALLBACK


def eo_source(country: str) -> DataSourceRef | None:
    """Sentinel-2 provenance record of a country Data Cube (B3 ``eo_source_ref``)."""
    try:
        return _resolve("eo_source_ref", "agroduet.data.stac_eo")(country)
    except Exception as exc:  # noqa: BLE001
        log.debug("eo_source_ref unavailable: %s", exc)
        return None


def _offline_mode() -> bool:
    return bool(config.OFFLINE) or os.getenv("AGRODUET_OFFLINE", "0") == "1"


def _ndvi_until(df: pd.DataFrame | None, on: date) -> pd.DataFrame | None:
    """Rows of an NDVI frame up to ``on`` (replay-safe) with at least one valid ``ndvi_mean``."""
    if _empty(df) or "ndvi_mean" not in df.columns:
        return None
    out = df.loc[np.asarray(_naive_index(df.index) < pd.Timestamp(on) + pd.Timedelta(days=1))]
    if out.empty or pd.to_numeric(out["ndvi_mean"], errors="coerce").notna().sum() == 0:
        return None
    return out


def ndvi_lookback_days() -> int:
    """Days before ``on`` in which an NDVI scene can still influence B1's drought class: the 10-day CDI
    persistence chain over the previous ~12 months plus the 16-day validity of a scene (B1 constants)."""
    try:
        ind = importlib.import_module("agroduet.drought.indicators")
        return int(ind.CDI_SPINUP_STEPS) * int(ind.CDI_STEP_DAYS) + int(ind.NDVI_MAX_AGE_DAYS)
    except (ImportError, AttributeError, TypeError, ValueError):
        return 376


def ndvi_contributes(ndvi: pd.Series | pd.DataFrame | None, on: date) -> bool:
    """True if ``ndvi`` has a valid observation within :func:`ndvi_lookback_days` up to ``on``.

    Older scenes alone (e.g. a live card two years after the end of the Data Cube archive) cannot affect
    the drought class, so the NDVI is then neither used nor listed as a data source of the card.
    """
    if ndvi is None or len(ndvi) == 0:
        return False
    values = ndvi["ndvi_mean"] if isinstance(ndvi, pd.DataFrame) and "ndvi_mean" in ndvi.columns else ndvi
    if isinstance(values, pd.DataFrame):
        values = values.iloc[:, 0]
    v = pd.to_numeric(values, errors="coerce")
    idx = _naive_index(v.index)
    start = pd.Timestamp(on) - pd.Timedelta(days=ndvi_lookback_days())
    mask = np.asarray((idx >= start) & (idx < pd.Timestamp(on) + pd.Timedelta(days=1))) & v.notna().to_numpy()
    return bool(mask.any())


def load_ndvi(field: FieldParcel, on: date) -> pd.DataFrame | None:
    """Field Sentinel-2 NDVI series up to ``on`` (B3), used for the NDVI anomaly of the drought class.

    Order of sources:

    1. B3 ``StacEOBackend`` (NOSTRADAMUS Data Cube STAC + Planetary Computer COG reads) for whole
       calendar years from :data:`EO_ARCHIVE_START` to ``on.year`` - B3 caches one STAC search per year
       and every processed scene. By default only that on-disk cache is read (no network; a new field
       needs ~1-2 min of COG reads, too slow for an API request). ``AGRODUET_RISKCARD_EO=1`` allows live
       reads (never in offline mode). Warm the cache with
       ``python -m agroduet.data.eo_backends ndvi --field <id> --start 2020-01-01 --end 2024-12-31 --max-cloud 40``.
    2. The committed B3 fixture ``tests/fixtures/eo_ndvi_<field id>.csv`` (real Sentinel-2 run).

    Observations after ``on`` are dropped, so the leave-one-year-out NDVI reference of B1 never uses
    later scenes in replay mode. Returns ``None`` before the archive starts or when nothing is
    available (the drought assessment then reports ``limitation.ndvi_unavailable``); never raises.
    """
    if on < EO_ARCHIVE_START:
        return None
    site = config.SITES.get(field.site_id)
    country = site.country if site is not None else "DE"
    live = os.getenv("AGRODUET_RISKCARD_EO", "0") == "1" and not _offline_mode()
    df: pd.DataFrame | None = None
    try:
        backend_cls = _resolve("StacEOBackend", "agroduet.data.eo_backends", "agroduet.data.stac_eo")
        kwargs: dict[str, Any] = {"country": country}
        if not live:  # cache-only: no STAC request and no COG read
            stac_cls = _resolve("NostradamusStac", "agroduet.data.stac_eo")
            url_for = _resolve("stac_url_for", "agroduet.data.stac_eo")
            kwargs.update(stac=stac_cls(url_for(country), offline=True), offline=True)
        backend = backend_cls(**kwargs)
        try:
            df = backend.ndvi_timeseries(field.geometry, EO_ARCHIVE_START, date(on.year, 12, 31),
                                         max_cloud=EO_MAX_CLOUD)
        finally:
            close = getattr(getattr(backend, "stac", None), "close", None)
            if callable(close):
                close()
    except Exception as exc:  # noqa: BLE001 - EO is optional and must never break a risk card
        log.warning("NDVI (NOSTRADAMUS Data Cube) unavailable for %s on %s: %s", field.id, on, exc)
        df = None
    out = _ndvi_until(df, on)
    if out is None:
        try:
            fixture = _resolve("load_ndvi_fixture", "agroduet.data.eo_backends")(field.id)
        except Exception as exc:  # noqa: BLE001
            log.debug("NDVI fixture unavailable for %s: %s", field.id, exc)
            fixture = None
        out = _ndvi_until(fixture, on)
        if out is not None:
            out.attrs["ndvi_origin"] = "fixture"
    else:
        out.attrs["ndvi_origin"] = "live" if live else "cache"
    return out


def _product_location(env_var: str, on: date, **extra: str) -> str | None:
    """Fill a NOSTRADAMUS product path/URL template from ``env_var`` (None if unset or missing locally).

    Placeholders: ``{date}`` (YYYY-MM-DD), ``{yyyymmdd}`` and the keyword arguments (e.g. ``{disease}``).
    """
    template = os.getenv(env_var, "").strip()
    if not template:
        return None
    try:
        loc = template.format(date=on.isoformat(), yyyymmdd=on.strftime("%Y%m%d"), **extra)
    except (KeyError, IndexError, ValueError) as exc:
        log.warning("invalid %s template %r: %s", env_var, template, exc)
        return None
    if "://" not in loc and not os.path.exists(loc):
        return None
    return loc


def discover_m4_scores(field: FieldParcel, on: date) -> dict[str, float] | None:
    """NOSTRADAMUS M4 disease-risk scores of ``field`` on ``on`` from daily rasters, if configured.

    ``AGRODUET_M4_TEMPLATE`` is a path or URL template such as ``/data/m4/{disease}_{yyyymmdd}.tif``;
    each raster is read with B2's ``field_risk_from_m4`` (mean over the field polygon, 0..1). The file
    layout of the real M4 product is an assumption until onboarding. Returns None if nothing is found.
    """
    if not os.getenv("AGRODUET_M4_TEMPLATE", "").strip():
        return None
    try:
        reader = _resolve("field_risk_from_m4", "agroduet.disease.m4_adapter", "agroduet.disease")
        table = _resolve("DISEASES_BY_CROP", "agroduet.disease.rules", "agroduet.disease")
        diseases = list(table.get(field.crop, [])) or list(DISEASE_IDS)
    except DependencyUnavailableError as exc:
        log.warning("M4 adapter unavailable: %s", exc)
        return None
    scores: dict[str, float] = {}
    for disease in diseases:
        loc = _product_location("AGRODUET_M4_TEMPLATE", on, disease=disease)
        if loc is None:
            continue
        try:
            value = reader(loc, field.geometry, disease)
        except Exception as exc:  # noqa: BLE001 - a broken raster must not break the card
            log.warning("M4 raster %s unreadable: %s", loc, exc)
            value = None
        if value is not None and math.isfinite(value):
            scores[disease] = float(value)
    return scores or None


def discover_m1_class(field: FieldParcel, on: date) -> str | None:
    """NOSTRADAMUS M1 CDI class at the field centroid from a daily/dekadal raster, if configured.

    ``AGRODUET_M1_TEMPLATE`` is a path or URL template (``{date}``, ``{yyyymmdd}``). Assumed encoding
    (to be confirmed at onboarding): EDO CDI map levels 0-6 in band 1, mapped by B1's
    ``drought_class_from_m1``. Returns None if not configured, missing, nodata or unreadable.
    """
    loc = _product_location("AGRODUET_M1_TEMPLATE", on)
    if loc is None:
        return None
    try:
        import rasterio
        from rasterio.warp import transform as warp_transform

        lat, lon = field_centroid(field)
        with rasterio.open(loc) as src:
            x, y = [lon], [lat]
            if src.crs is not None and src.crs.to_string() != "EPSG:4326":
                x, y = warp_transform("EPSG:4326", src.crs, x, y)
            value = float(next(src.sample([(x[0], y[0])]))[0])
            nodata = src.nodata
        if not math.isfinite(value) or (nodata is not None and value == nodata):
            return None
        return normalize_m1_class(int(round(value)))
    except Exception as exc:  # noqa: BLE001
        log.warning("M1 raster %s unusable: %s", loc, exc)
        return None


def compute_growth_stage(field: FieldParcel, on: date, daily: pd.DataFrame) -> GrowthStage:
    """Growth stage on ``on`` (B2 phenology).

    Between the assumed harvest and the next sowing the field carries no crop: once the season's crop has
    been ripe (Zadoks >= :data:`RIPE_ZADOKS`) for more than :data:`POST_RIPE_DAYS` days, the stage is
    :func:`no_crop_stage` instead of the previous season's crop at Zadoks 92 - the rule by which the time
    series (:mod:`agroduet.engine.timeseries`) shows no stage on those days (fix of defect D3, 2026-11-30).
    """
    sowing = _resolve("season_sowing_date", "agroduet.disease.phenology", "agroduet.disease")(field, on)
    fn = _resolve("growth_stage", "agroduet.disease.phenology", "agroduet.disease")
    site = config.SITES.get(field.site_id)
    if site is not None and _accepts(fn, "lat"):
        gs = fn(field.crop, sowing, daily, on, lat=site.lat)
    else:
        gs = fn(field.crop, sowing, daily, on)
    if gs.zadoks >= RIPE_ZADOKS and crop_harvested(field, sowing, on, daily):
        return no_crop_stage(on)
    return gs


def assumed_harvest_end(zadoks: pd.Series) -> pd.Timestamp | None:
    """Last day on which a season's crop is assumed to stand on the field: :data:`POST_RIPE_DAYS` after the
    first day with Zadoks >= :data:`RIPE_ZADOKS` (heuristic); ``None`` while the crop is not ripe.

    ``zadoks`` is the season's daily stage series from sowing (B2 ``growth_stage_series``). Shared by the
    risk card (:func:`compute_growth_stage`) and the time series (``timeseries._zadoks_series``).
    """
    ripe = zadoks.index[np.asarray(zadoks.to_numpy(dtype=float) >= RIPE_ZADOKS)]
    if not len(ripe):
        return None
    return pd.Timestamp(ripe[0]).normalize() + pd.Timedelta(days=POST_RIPE_DAYS)


def crop_harvested(field: FieldParcel, sowing: date, on: date, daily: pd.DataFrame) -> bool:
    """True if the crop sown on ``sowing`` is assumed harvested by ``on`` (:func:`assumed_harvest_end`);
    only weather up to ``on`` is used."""
    series_fn = _resolve("growth_stage_series", "agroduet.disease.phenology", "agroduet.disease")
    site = config.SITES.get(field.site_id)
    kwargs = {"lat": site.lat} if site is not None and _accepts(series_fn, "lat") else {}
    d = daily.loc[np.asarray(_naive_index(daily.index).normalize() <= pd.Timestamp(on))]
    s = series_fn(field.crop, sowing, d, **kwargs)
    s.index = _naive_index(s.index).normalize()
    end = assumed_harvest_end(s[s.index <= pd.Timestamp(on)])
    return end is not None and pd.Timestamp(on) > end


def no_crop_stage(on: date) -> GrowthStage:
    """Stage reported between the assumed harvest and the next sowing: no crop on the field
    (label ``gs.no_crop``; Zadoks 00 and 0 degC-days, because the next crop is not sown yet)."""
    return GrowthStage(date=on, zadoks=NO_CROP_ZADOKS, label_key=NO_CROP_LABEL_KEY, gdd_since_sowing=0.0,
                       source="agroduet-gdd")


def next_sowing_date(field: FieldParcel, on: date) -> date:
    """First sowing date of the field (its sowing month and day) after the season that contains ``on``."""
    sow_fn = _resolve("season_sowing_date", "agroduet.disease.phenology", "agroduet.disease")
    return sow_fn(field, sow_fn(field, on) + timedelta(days=366))


def compute_disease_risks(field: FieldParcel, on: date, hourly_hist: pd.DataFrame, daily_hist: pd.DataFrame,
                          hourly_fc: pd.DataFrame | None) -> list[DiseaseRisk]:
    """Rule-based disease risks (B2 ``disease_risks``)."""
    fn = _resolve("disease_risks", "agroduet.disease.rules", "agroduet.disease")
    return list(fn(field, on, hourly_hist, daily_hist, hourly_fc))


@dataclass
class DroughtResult:
    """Indicator-based drought status plus B1's limitation keys and diagnostics."""

    status: DroughtStatus
    limitations: list[str] = dc_field(default_factory=list)
    details: dict[str, Any] = dc_field(default_factory=dict)


def compute_drought(field: FieldParcel, on: date, daily_hist: pd.DataFrame, daily_fc: pd.DataFrame | None,
                    ndvi: pd.Series | pd.DataFrame | None, *, irrigation_mm: pd.Series | None = None) -> DroughtResult:
    """AgroDuet indicator drought status (B1 ``assess_drought`` or contract ``drought_status``), no M1.

    ``irrigation_mm`` (irrigated plots: logged or assumed applications, mm per day) enters B1's water balance.
    """
    try:
        assess = _resolve("assess_drought", "agroduet.drought.indicators", "agroduet.drought")
    except DependencyUnavailableError:
        assess = None
    if assess is not None:
        if irrigation_mm is not None and _accepts(assess, "irrigation_mm"):
            res = assess(field, on, daily_hist, daily_fc, ndvi, None, irrigation_mm=irrigation_mm)
        else:
            res = assess(field, on, daily_hist, daily_fc, ndvi, None)
        return DroughtResult(status=res.status, limitations=list(getattr(res, "limitations", []) or []),
                             details=dict(getattr(res, "details", {}) or {}))
    fn = _resolve("drought_status", "agroduet.drought.indicators", "agroduet.drought")
    return DroughtResult(status=fn(field, on, daily_hist, daily_fc, ndvi, None))


def normalize_m1_class(value: Any) -> str:
    """Map an M1 / EDO CDI class (name or EDO level 0-6) to an AgroDuet ``DroughtClass``."""
    if isinstance(value, str) and value in DROUGHT_CLASSES:
        return value
    try:
        fn = _resolve("drought_class_from_m1", "agroduet.drought.indicators", "agroduet.drought")
    except DependencyUnavailableError:
        raise ValueError(f"unknown M1 CDI class {value!r}") from None
    return fn(value)


def topsoil_moisture_percentile(daily_hist: pd.DataFrame | None, on: date) -> float | None:
    """Percentile (0-100) of the 0-7 cm soil moisture vs. its 1991-2020 day-of-year climatology.

    Uses B1's ``soil_moisture_percentile`` on a trailing 3-day running mean (smoothing is a heuristic).
    ``daily_hist`` may extend beyond ``on`` up to the end of the 1991-2020 reference period
    (:func:`reference_frame`); only values up to ``on`` are returned. Returns ``None`` when the layer,
    the climatology or B1 is unavailable.
    """
    if _empty(daily_hist) or "sm_0_7" not in daily_hist.columns:
        return None
    try:
        pct_fn = _resolve("soil_moisture_percentile", "agroduet.drought.indicators", "agroduet.drought")
    except DependencyUnavailableError:
        return None
    sm = pd.to_numeric(daily_hist["sm_0_7"], errors="coerce")
    sm.index = _naive_index(sm.index).normalize()
    sm = sm[sm.index <= pd.Timestamp(reference_end(on))]
    if sm[sm.index <= pd.Timestamp(on)].notna().sum() < 365:
        return None
    smooth = sm.rolling(TOPSOIL_SMOOTH_DAYS, min_periods=2).mean()   # trailing window: causal
    try:
        pct = pct_fn(smooth).dropna()
    except Exception as exc:  # noqa: BLE001
        log.debug("topsoil percentile failed: %s", exc)
        return None
    pct = pct[(pct.index <= pd.Timestamp(on))
              & (pct.index >= pd.Timestamp(on) - pd.Timedelta(days=TOPSOIL_MAX_LAG_DAYS))]
    return float(pct.iloc[-1]) if len(pct) else None


# ================================================================================================
# Cross-domain fusion: drought -> attainable yield -> economic threshold
# ================================================================================================
def _interp(anchors: Sequence[tuple[float, float]], x: float) -> float:
    xs = [a[0] for a in anchors]
    ys = [a[1] for a in anchors]
    return float(np.interp(float(x), xs, ys))


def drought_stage_weight(zadoks: int) -> float:
    """Relative sensitivity (0..1) of grain yield to water deficit at a Zadoks stage (FAO-33 Ky ratios)."""
    return _interp(_DROUGHT_STAGE_ANCHORS, zadoks)


def drought_yield_factor(cdi_class: str, zadoks: int, irrigated: bool = False,
                         water_stressed: bool | None = None) -> float:
    """Multiplicative attainable-yield factor (0..1) for the current drought class and growth stage.

    ``1 - CDI_YIELD_PENALTY[class] x drought_stage_weight(zadoks)``. An irrigated plot gets 1.0 only while
    its modelled root zone (water balance including the logged or assumed irrigation) is not water-stressed
    (``water_stressed`` False, i.e. Ks = 1; limitation ``limit.irrigated_no_drought_penalty``); a stressed
    irrigated plot gets the rain-fed factor (``limit.irrigated_water_stress``). ``water_stressed=None``
    (unknown) keeps the former assumption that the irrigation advice is followed.
    """
    if cdi_class not in CDI_YIELD_PENALTY:
        raise ValueError(f"unknown drought class {cdi_class!r}")
    if irrigated and not water_stressed:
        return 1.0
    return _clamp(1.0 - CDI_YIELD_PENALTY[cdi_class] * drought_stage_weight(zadoks))


def yield_potential(field: FieldParcel, drought: DroughtStatus, gs: GrowthStage, *,
                    water_stressed: bool | None = None) -> float:
    """Drought-adjusted attainable yield (t/ha) = expected yield x :func:`drought_yield_factor`.

    Heuristic snapshot (current class x current stage sensitivity); it does not accumulate drought
    damage over the season (to be replaced by an M1/crop-model based estimate after calibration). The
    expected yield of the field is itself an assumption (``FieldParcel.expected_yield_t_ha``).
    """
    factor = drought_yield_factor(drought.cdi_class, gs.zadoks, irrigated=field.irrigated,
                                  water_stressed=water_stressed)
    return round(float(field.expected_yield_t_ha) * factor, 3)


def stage_sensitivity(zadoks: int, disease: str | None = None) -> float:
    """Relative yield sensitivity (0..1) to a disease at a growth stage (heuristic curves)."""
    anchors = _FHB_STAGE_ANCHORS if disease == "fusarium_head_blight" else _FOLIAR_STAGE_ANCHORS
    return _interp(anchors, zadoks)


def max_loss_fraction(disease: str) -> float:
    """Yield-loss fraction at risk score 1 and full stage sensitivity (see :data:`LOSS_REFERENCES`)."""
    return MAX_LOSS_FRACTION.get(disease, DEFAULT_MAX_LOSS_FRACTION)


def damage_fraction(score: float) -> float:
    """Heuristic convex risk-to-loss function ``f(score) = score ** 2`` (share of the maximum loss)."""
    return _clamp(float(score)) ** DAMAGE_EXPONENT


def decide(net_benefit_eur_ha: float, band: float = DECISION_BAND_EUR_HA) -> str:
    """``treat`` if net > +band, ``do_not_treat`` if net < -band, else ``borderline`` (-> scouting)."""
    if net_benefit_eur_ha > band:
        return "treat"
    if net_benefit_eur_ha < -band:
        return "do_not_treat"
    return "borderline"


def economic_assessment(field: FieldParcel, disease: DiseaseRisk, gs: GrowthStage, yield_pot: float,
                        price_eur_t: float | None = None, *, treatment_cost_eur_ha: float | None = None,
                        efficacy: float | None = None) -> EconomicAssessment:
    """Economic threshold of one fungicide decision.

    ``expected_loss = yield_pot x max_loss_fraction[disease] x f(score) x stage_sensitivity(zadoks)``,
    ``avoidable_loss_eur = expected_loss x efficacy x price``, ``cost = fungicide + application``,
    ``net = avoidable - cost``; decision via :func:`decide` (+-10 EUR/ha band).
    """
    price = float(price_eur_t) if price_eur_t is not None else default_price(field.crop)
    cost = float(treatment_cost_eur_ha) if treatment_cost_eur_ha is not None else default_treatment_cost()
    eff = float(efficacy) if efficacy is not None else float(config.FUNGICIDE_EFFICACY)
    if price < 0 or cost < 0 or not 0.0 <= eff <= 1.0:
        raise ValueError("price and cost must be >= 0 and efficacy within [0, 1]")
    ypot = max(0.0, float(yield_pot))
    expected_loss = (ypot * max_loss_fraction(disease.disease) * damage_fraction(disease.score)
                     * stage_sensitivity(gs.zadoks, disease.disease))
    avoidable = expected_loss * eff * price
    net = round(avoidable - cost, 2)
    return EconomicAssessment(
        yield_potential_t_ha=round(ypot, 3),
        expected_loss_t_ha=round(expected_loss, 3),
        avoidable_loss_eur_ha=round(avoidable, 2),
        treatment_cost_eur_ha=round(cost, 2),
        net_benefit_eur_ha=net,
        price_eur_t=round(price, 2),
        decision=decide(net),
    )


# ================================================================================================
# NOSTRADAMUS overrides (M4 disease scores, M1 drought class)
# ================================================================================================
def _clean_score(value: Any) -> float | None:
    v = _finite(value)
    return None if v is None else round(_clamp(v), 3)


def apply_m4_scores(risks: Sequence[DiseaseRisk], m4_scores: Mapping[str, Any] | None,
                    on: date) -> tuple[list[DiseaseRisk], dict[str, float]]:
    """Override rule scores with NOSTRADAMUS M4 scores (source ``nostradamus-m4``).

    Returns the new risk list and ``{disease: rule score}`` for every overridden disease (used for the
    agreement part of the confidence). Diseases only present in M4 are added (valid ids only);
    forecast scores stay rule-based (M4 delivers the current day). The rule drivers of an overridden
    disease are kept for information with weight 0, so the driver weights sum to the shown (M4) score.
    """
    if not m4_scores:
        return list(risks), {}
    out: list[DiseaseRisk] = []
    rule_scores: dict[str, float] = {}
    for r in risks:
        m4 = _clean_score(m4_scores.get(r.disease))
        if m4 is None:
            out.append(r)
            continue
        rule_scores[r.disease] = r.score
        drivers = [Driver(key="driver.m4_score", value=m4, unit="0-1", weight=m4, source="nostradamus-m4"),
                   Driver(key="driver.rule_score", value=r.score, unit="0-1", weight=0.0, source="agroduet-rules")]
        # the rule drivers stay as information but no longer explain the score (weights sum to the M4 score)
        info = [d.model_copy(update={"weight": 0.0}) for d in r.drivers]
        out.append(r.model_copy(update={"score": m4, "level": level_for_score(m4), "source": "nostradamus-m4",
                                        "drivers": drivers + info}))
    known = {r.disease for r in risks}
    for disease, value in m4_scores.items():
        m4 = _clean_score(value)
        if disease in known or disease not in DISEASE_IDS or m4 is None:
            continue
        out.append(DiseaseRisk(disease=disease, date=on, score=m4, level=level_for_score(m4),
                               drivers=[Driver(key="driver.m4_score", value=m4, unit="0-1", weight=m4,
                                               source="nostradamus-m4")],
                               source="nostradamus-m4"))
    return out, rule_scores


def apply_m1_class(status: DroughtStatus, m1_cdi_class: Any | None) -> tuple[DroughtStatus, str | None]:
    """Override the indicator CDI class with the NOSTRADAMUS M1 class (source ``nostradamus-m1``).

    Returns the (possibly) new status and the indicator class it replaced (None without M1).
    """
    if m1_cdi_class is None:
        return status, None
    m1 = normalize_m1_class(m1_cdi_class)
    return status.model_copy(update={"cdi_class": m1, "source": "nostradamus-m1"}), status.cdi_class


def class_agreement(a: str | None, b: str | None) -> float:
    """Agreement (0..1) of two drought classes by severity distance (heuristic: 1.0 / 0.7 / 0.4)."""
    if a is None or b is None:
        return SINGLE_SOURCE_AGREEMENT
    diff = abs(_CLASS_SEVERITY.get(a, 0) - _CLASS_SEVERITY.get(b, 0))
    return {0: 1.0, 1: 0.7}.get(diff, 0.4)


# ================================================================================================
# Risk card
# ================================================================================================
@dataclass
class _Ctx:
    field: FieldParcel
    on: date
    lang: str
    replay: bool
    gs: GrowthStage
    drought: DroughtStatus
    indicator_class: str | None
    drought_limitations: list[str]
    drought_details: dict[str, Any]
    yield_factor: float
    yield_pot: float
    price: float
    cost: float
    efficacy: float
    defaulted_economics: tuple[str, ...]   # economic parameters taken from the config defaults
    daily_hist: pd.DataFrame
    daily_fc: pd.DataFrame | None
    hourly_fc: pd.DataFrame | None
    completeness: dict[str, float]
    proxy_forecast: bool
    weather_id: str
    drought_source_ids: list[str]
    daily_ref: pd.DataFrame | None = None   # daily data up to reference_end(on) (drought percentiles)
    irrigation: "IrrigationPlan | None" = None   # irrigated plots: logged or assumed applications
    water_stressed: bool | None = None          # modelled root zone water-stressed today (Ks < 1)

    @property
    def gs_key(self) -> str:
        key = self.gs.label_key
        return key if explain.has_key(key) else gs_label_key(self.gs.zadoks)

    @property
    def drought_agreement(self) -> float:
        if self.indicator_class is None:
            return SINGLE_SOURCE_AGREEMENT
        return class_agreement(self.drought.cdi_class, self.indicator_class)

    @property
    def reference_after_date(self) -> bool:
        """True if the 1991-2020 reference period of the indicators extends beyond the card date."""
        return self.replay and self.on < REFERENCE_PERIOD_END

    def common_limitations(self) -> list[str]:
        lims = ["limit.replay_perfect_forecast"] if self.proxy_forecast else []
        if self.field.site_id not in PHENOLOGY_CALIBRATION_SITES:
            lims.append("limit.phenology_not_validated_site")
        return lims

    def drought_basis_limitations(self, *, full: bool) -> list[str]:
        lims: list[str] = []
        if self.drought.source == "nostradamus-m1":
            if self.indicator_class is not None and self.indicator_class != self.drought.cdi_class:
                lims.append("limit.m1_indicator_disagreement")
        else:
            lims.append("limit.indicators_baseline")
        if self.reference_after_date:
            lims.append("limit.replay_reference_period")
        if full:
            lims.extend(self.drought_limitations)
        else:
            lims.extend(k for k in self.drought_limitations if k in _DROUGHT_QUALITY_LIMITATIONS)
        return lims


def _rec(ctx: _Ctx, *, kind: str, key: str, priority: int, confidence: float, params: dict[str, Any],
         target: str | None = None, amount: float | None = None, economic: EconomicAssessment | None = None,
         window_days: int | None = None, drivers: Sequence[Driver] = (), limitations: Sequence[str] = (),
         sources: Sequence[str] = ()) -> Recommendation:
    conf = round(_clamp(confidence), 2)
    p = dict(params)
    window_start = window_end = None
    if window_days is not None:
        window_start, window_end = ctx.on, ctx.on + timedelta(days=window_days)
        p.setdefault("window_end", window_end.isoformat())
    p["confidence_pct"] = int(round(conf * 100))
    expl = Explanation(
        summary_key=key, params=p, text=explain.render(key, p, ctx.lang), drivers=list(drivers),
        data_sources=_dedupe(sources), limitations=_dedupe(list(limitations) + ctx.common_limitations()),
    )
    return Recommendation(
        id=f"{ctx.field.id}:{ctx.on.isoformat()}:{kind}:{target or 'field'}", kind=kind, priority=priority,
        window_start=window_start, window_end=window_end, target=target, amount=amount, economic=economic,
        confidence=conf, explanation=expl,
    )


def _economic_drivers(ctx: _Ctx, risk: DiseaseRisk, econ: EconomicAssessment) -> list[Driver]:
    return [
        Driver(key="driver.risk_score", value=round(risk.score, 3), unit="0-1", source=risk.source),
        Driver(key="driver.damage_fraction", value=round(damage_fraction(risk.score), 3), unit="0-1"),
        Driver(key="driver.max_loss_fraction", value=max_loss_fraction(risk.disease), unit="0-1"),
        Driver(key="driver.stage_sensitivity", value=round(stage_sensitivity(ctx.gs.zadoks, risk.disease), 3),
               unit="0-1"),
        Driver(key="driver.drought_yield_factor", value=round(ctx.yield_factor, 3), unit="0-1",
               source=ctx.drought.source),
        Driver(key="driver.yield_potential", value=econ.yield_potential_t_ha, unit="t/ha", source=ctx.drought.source),
        Driver(key="driver.expected_loss", value=econ.expected_loss_t_ha, unit="t/ha"),
        Driver(key="driver.avoidable_loss", value=econ.avoidable_loss_eur_ha, unit="EUR/ha"),
        Driver(key="driver.treatment_cost", value=econ.treatment_cost_eur_ha, unit="EUR/ha"),
        Driver(key="driver.net_benefit", value=econ.net_benefit_eur_ha, unit="EUR/ha"),
    ]


def _disease_params(ctx: _Ctx, risk: DiseaseRisk, econ: EconomicAssessment) -> dict[str, Any]:
    return {
        "disease": f"disease.{risk.disease}", "disease_id": risk.disease,
        "score_pct": int(round(risk.score * 100)), "level": f"level.{risk.level}",
        "gs": ctx.gs_key, "zadoks": ctx.gs.zadoks,
        "yield_pot": econ.yield_potential_t_ha, "expected_yield": ctx.field.expected_yield_t_ha,
        "yield_factor": round(ctx.yield_factor, 3), "cdi_class": f"drought.{ctx.drought.cdi_class}",
        "expected_loss": econ.expected_loss_t_ha, "avoidable": econ.avoidable_loss_eur_ha,
        "cost": econ.treatment_cost_eur_ha, "net": econ.net_benefit_eur_ha, "price": econ.price_eur_t,
        "band": DECISION_BAND_EUR_HA, "decision": f"decision.{econ.decision}", "source": f"source.{risk.source}",
    }


def _disease_confidence(ctx: _Ctx, risk: DiseaseRisk, rule_scores: Mapping[str, float]) -> float:
    c = ctx.completeness
    completeness = 0.4 * c["hourly_hist"] + 0.2 * c["hourly_fc"] + 0.2 * c["drought"] + 0.2 * c["growth_stage"]
    if risk.source == "nostradamus-m4" and risk.disease in rule_scores:
        agreement = 1.0 - abs(risk.score - rule_scores[risk.disease])
    else:
        agreement = SINGLE_SOURCE_AGREEMENT
    return completeness * agreement


def _disease_limitations(ctx: _Ctx, risk: DiseaseRisk, rule_scores: Mapping[str, float]) -> list[str]:
    lims: list[str] = []
    if risk.source == "nostradamus-m4":
        if risk.forecast_scores:
            lims.append("limit.m4_forecast_from_rules")
        if risk.disease in rule_scores and abs(risk.score - rule_scores[risk.disease]) > DISAGREEMENT_LIMIT:
            lims.append("limit.m4_rules_disagreement")
    else:
        lims.append("limit.rules_baseline")
    if ctx.hourly_fc is None:
        lims.append("limit.no_forecast")
    lims += ["limit.loss_parameters_heuristic", "limit.per_disease_economics", "limit.expected_yield_assumption"]
    if not ctx.field.irrigated:
        lims.append("limit.yield_potential_heuristic")
    elif ctx.water_stressed:
        lims += ["limit.irrigated_water_stress", "limit.yield_potential_heuristic"]
    else:
        lims.append("limit.irrigated_no_drought_penalty")
    if ctx.field.irrigated and ctx.irrigation is not None and not ctx.irrigation.logged:
        lims.append("limit.irrigation_assumed_applied")
    lims += ctx.drought_basis_limitations(full=False)
    lims += economics_default_limitations(ctx.defaulted_economics)
    if risk.disease == "fusarium_head_blight":
        lims.append("limit.mycotoxin_not_modelled")
    return lims


ECONOMIC_PARAMETERS: tuple[str, ...] = ("price", "cost", "efficacy")


def economics_default_limitations(defaulted: Sequence[str]) -> list[str]:
    """Limitation keys for the economic parameters that were NOT supplied by the user.

    All three defaulted -> ``limit.economics_defaults``; otherwise one key per defaulted parameter
    (``limit.economics_default_price`` / ``_cost`` / ``_efficacy``), so a user who set price and cost
    is told only that the efficacy is still the default (regression fix 2026-11-30).
    """
    names = [n for n in ECONOMIC_PARAMETERS if n in set(defaulted)]
    if not names:
        return []
    if len(names) == len(ECONOMIC_PARAMETERS):
        return ["limit.economics_defaults"]
    return [f"limit.economics_default_{n}" for n in names]


def _disease_sources(ctx: _Ctx, risk: DiseaseRisk) -> list[str]:
    src = [ctx.weather_id, "agroduet-gdd"]
    src.append(NOSTRADAMUS_M4_SOURCE.id if risk.source == "nostradamus-m4" else "agroduet-rules")
    return src + ctx.drought_source_ids + ["agroduet-economics"]


def _disease_recommendations(ctx: _Ctx, diseases: Sequence[DiseaseRisk],
                             rule_scores: Mapping[str, float]) -> list[Recommendation]:
    assessed = [(r, economic_assessment(ctx.field, r, ctx.gs, ctx.yield_pot, ctx.price,
                                        treatment_cost_eur_ha=ctx.cost, efficacy=ctx.efficacy)) for r in diseases]
    treat = [(r, e) for r, e in assessed if e.decision == "treat"]
    border = [(r, e) for r, e in assessed if e.decision == "borderline"]
    recs: list[Recommendation] = []
    for r, e in treat:
        recs.append(_rec(ctx, kind="fungicide", key="rec.fungicide", priority=1, target=r.disease, economic=e,
                         confidence=_disease_confidence(ctx, r, rule_scores), params=_disease_params(ctx, r, e),
                         window_days=FUNGICIDE_WINDOW_DAYS, drivers=_economic_drivers(ctx, r, e) + list(r.drivers),
                         limitations=_disease_limitations(ctx, r, rule_scores), sources=_disease_sources(ctx, r)))
    for r, e in border:
        recs.append(_rec(ctx, kind="scouting", key="rec.scouting_borderline", priority=2, target=r.disease, economic=e,
                         confidence=_disease_confidence(ctx, r, rule_scores), params=_disease_params(ctx, r, e),
                         window_days=SCOUTING_WINDOW_DAYS, drivers=_economic_drivers(ctx, r, e) + list(r.drivers),
                         limitations=_disease_limitations(ctx, r, rule_scores), sources=_disease_sources(ctx, r)))
    if not treat:
        # Forward look: would the highest forecast score make a treatment pay off?
        for r, e in assessed:
            if e.decision != "do_not_treat":
                continue
            fc = [s for s in (_finite(x) for x in r.forecast_scores) if s is not None]
            if not fc or max(fc) <= r.score:
                continue
            peak = _clamp(max(fc))
            e_fc = economic_assessment(ctx.field, r.model_copy(update={"score": peak}), ctx.gs, ctx.yield_pot,
                                       ctx.price, treatment_cost_eur_ha=ctx.cost, efficacy=ctx.efficacy)
            if e_fc.decision != "treat":
                continue
            params = _disease_params(ctx, r, e) | {"forecast_pct": int(round(peak * 100)), "days": len(fc),
                                                    "net_fc": e_fc.net_benefit_eur_ha}
            drivers = [Driver(key="driver.forecast_risk_max", value=round(peak, 3), unit="0-1", source=r.source)]
            recs.append(_rec(ctx, kind="scouting", key="rec.scouting_forecast", priority=2, target=r.disease,
                             economic=e, confidence=_disease_confidence(ctx, r, rule_scores), params=params,
                             window_days=len(fc), drivers=drivers + _economic_drivers(ctx, r, e) + list(r.drivers),
                             limitations=_disease_limitations(ctx, r, rule_scores), sources=_disease_sources(ctx, r)))
    if not treat and not border and assessed:
        r, e = max(assessed, key=lambda re_: (re_[1].net_benefit_eur_ha, re_[0].score))
        recs.append(_rec(ctx, kind="no_fungicide", key="rec.no_fungicide", priority=3, target=r.disease, economic=e,
                         confidence=_disease_confidence(ctx, r, rule_scores), params=_disease_params(ctx, r, e),
                         drivers=_economic_drivers(ctx, r, e) + list(r.drivers),
                         limitations=_disease_limitations(ctx, r, rule_scores), sources=_disease_sources(ctx, r)))
    return recs


@dataclass(frozen=True)
class WaterState:
    """Root-zone water status used by the irrigation rule."""

    depletion_mm: float
    taw_mm: float
    raw_mm: float
    from_water_balance: bool


def water_state(field: FieldParcel, drought: DroughtStatus, details: Mapping[str, Any]) -> WaterState | None:
    """Depletion / TAW / RAW from B1's FAO-56 bucket diagnostics, else a documented FAO-56 fallback."""
    depletion = _finite(drought.water_deficit_mm)
    wb = details.get("water_balance") if isinstance(details, Mapping) else None
    if depletion is not None and isinstance(wb, Mapping):
        taw, raw = _finite(wb.get("taw_mm")), _finite(wb.get("raw_mm"))
        if taw and raw is not None:
            return WaterState(depletion, taw, raw, True)
    if depletion is None or not field.soil_field_capacity_mm:
        return None
    taw = float(field.soil_field_capacity_mm)
    return WaterState(depletion, taw, P_DEPLETION_DEFAULT * taw, False)


def _round_to(x: float, step: float) -> float:
    return float(step * round(x / step))


@dataclass(frozen=True)
class IrrigationPlan:
    """Irrigation applications of an irrigated plot up to the card date (mm per day)."""

    applications: pd.Series            # index = application days (<= on), values = mm
    logged: bool                       # True: from a log supplied by the caller; False: assumed
    last_advice: date | None = None    # day of the last (assumed) AgroDuet advice before the card date
    last_amount: float | None = None   # amount of that advice (mm)


def irrigation_season_open(zadoks: float | None, t7: float | None) -> bool:
    """Irrigation advice is meaningful (heuristic gates): Zadoks within :data:`IRRIGATION_ZADOKS` and a
    7-day mean temperature of at least :data:`IRRIGATION_MIN_TMEAN_C` (unknown temperature counts as open)."""
    if zadoks is None or not math.isfinite(float(zadoks)):
        return False
    if not IRRIGATION_ZADOKS[0] <= int(zadoks) < IRRIGATION_ZADOKS[1]:
        return False
    return t7 is None or not math.isfinite(float(t7)) or t7 >= IRRIGATION_MIN_TMEAN_C


def irrigation_need_mm(depletion_mm: float, taw_mm: float) -> float:
    """Water needed to refill the root zone to :data:`IRRIGATION_REFILL_FRACTION` of TAW (5 mm steps)."""
    return _round_to(depletion_mm - (1.0 - IRRIGATION_REFILL_FRACTION) * taw_mm, IRRIGATION_ROUND_MM)


def irrigation_application_mm(need_mm: float) -> float:
    """Depth of ONE application: the need, capped at :data:`IRRIGATION_MAX_APPLICATION_MM` (heuristic)."""
    return float(min(need_mm, IRRIGATION_MAX_APPLICATION_MM))


def assumed_irrigation(field: FieldParcel, on: date, daily: pd.DataFrame | None) -> IrrigationPlan | None:
    """Assumed irrigation history of an irrigated plot: every earlier AgroDuet advice applied in full.

    Applied irrigation cannot be logged yet. To keep the water balance, the advice and the attainable
    yield of an irrigated plot consistent, the engine replays its own irrigation rule over the season up
    to the day before ``on`` with B1's FAO-56 water balance: whenever the end-of-day depletion exceeds RAW
    inside the irrigation season (:func:`irrigation_season_open`), less than
    :data:`IRRIGATION_RAIN_SKIP_MM` of rain fell in the following 3 days (observed weather stands in for
    the forecast of those days) and no earlier advice is younger than :data:`IRRIGATION_MIN_INTERVAL_DAYS`,
    one application of :func:`irrigation_application_mm` is assumed on the following day. ASSUMPTION
    (limitation ``limit.irrigation_assumed_applied``); returns None for rain-fed plots or without data.
    """
    if not field.irrigated or not field.soil_field_capacity_mm or _empty(daily):
        return None
    wb_fn = _resolve("water_balance", "agroduet.drought.indicators", "agroduet.drought")
    sow_fn = _resolve("season_sowing_date", "agroduet.drought.indicators")
    clim_fn = _resolve("detect_climate", "agroduet.drought.indicators")
    d = daily.copy()
    d.index = _naive_index(d.index).normalize()
    d = d[~d.index.duplicated(keep="last")].sort_index()
    on_ts = pd.Timestamp(on)
    d = d[d.index <= on_ts]
    if d.empty or "precip" not in d.columns or "et0" not in d.columns:
        return None
    sowing = sow_fn(field.sowing_date, on)
    climate = clim_fn(d)
    stage_fn = _resolve("growth_stage_series", "agroduet.disease.phenology", "agroduet.disease")
    b2_sowing = _resolve("season_sowing_date", "agroduet.disease.phenology", "agroduet.disease")(field, on)
    site = config.SITES.get(field.site_id)
    kwargs = {"lat": site.lat} if site is not None and _accepts(stage_fn, "lat") else {}
    zadoks = stage_fn(field.crop, b2_sowing, d, **kwargs)
    zadoks.index = _naive_index(zadoks.index).normalize()
    if "tmean" in d.columns:
        tm = pd.to_numeric(d["tmean"], errors="coerce")
    else:
        tm = (pd.to_numeric(d.get("tmin"), errors="coerce") + pd.to_numeric(d.get("tmax"), errors="coerce")) / 2.0
    t7 = tm.rolling(7, min_periods=4).mean()
    rain = pd.to_numeric(d["precip"], errors="coerce").fillna(0.0)
    rain_next3 = rain[::-1].rolling(3, min_periods=1).sum()[::-1].shift(-1).fillna(0.0)   # days d+1..d+3
    applications: dict[pd.Timestamp, float] = {}
    last_advice: pd.Timestamp | None = None
    last_amount: float | None = None
    cursor = pd.Timestamp(sowing)
    for _ in range(400):   # at most one application every IRRIGATION_MIN_INTERVAL_DAYS within a season
        wb = wb_fn(d, float(field.soil_field_capacity_mm), field.crop, sowing,
                   irrigation_mm=pd.Series(applications, dtype=float), end=on, climate=climate)
        cand = wb[(wb.index >= cursor) & (wb.index < on_ts) & ~wb["data_gap"].astype(bool)
                  & (wb["depletion_mm"] > wb["raw_mm"])]
        found = None
        for day, row in cand.iterrows():
            if not irrigation_season_open(_finite(zadoks.get(day)), _finite(t7.get(day))):
                continue
            if float(rain_next3.get(day, 0.0)) >= IRRIGATION_RAIN_SKIP_MM:
                continue
            amount = irrigation_application_mm(irrigation_need_mm(float(row["depletion_mm"]), float(row["taw_mm"])))
            if amount >= IRRIGATION_ROUND_MM:
                found = (day, amount)
                break
        if found is None:
            break
        day, amount = found
        applications[day + pd.Timedelta(days=1)] = amount
        last_advice, last_amount = day, amount
        cursor = day + pd.Timedelta(days=IRRIGATION_MIN_INTERVAL_DAYS)
    series = pd.Series(applications, dtype=float).sort_index()
    return IrrigationPlan(applications=series, logged=False,
                          last_advice=None if last_advice is None else last_advice.date(), last_amount=last_amount)


def logged_irrigation(log_mm: Mapping[Any, float] | pd.Series, on: date) -> IrrigationPlan:
    """Irrigation plan from a log ``{date: mm}`` supplied by the caller (only days up to ``on``)."""
    s = pd.Series(log_mm, dtype=float) if not isinstance(log_mm, pd.Series) else log_mm.astype(float)
    s.index = _naive_index(s.index).normalize()
    s = s[(s.index <= pd.Timestamp(on)) & (s > 0)].groupby(level=0).sum().sort_index()
    return IrrigationPlan(applications=s, logged=True)


def _irrigation_recommendation(ctx: _Ctx) -> Recommendation | None:
    if not ctx.field.irrigated:
        return None
    t7 = mean_temperature(ctx.daily_hist, ctx.on, 7)
    if not irrigation_season_open(ctx.gs.zadoks, t7):
        return None
    ws = water_state(ctx.field, ctx.drought, ctx.drought_details)
    if ws is None or ws.depletion_mm <= ws.raw_mm:
        return None
    plan = ctx.irrigation
    lims = ["limit.irrigation_rule_heuristic"]
    if plan is not None and not plan.logged:
        lims.append("limit.irrigation_assumed_applied")
    elif plan is None:
        lims.append("limit.irrigation_not_logged")
    if not ws.from_water_balance:
        lims.append("limit.water_balance_fallback")
    sources = [ctx.weather_id, "agroduet-indicators", "agroduet-gdd"] + ctx.drought_source_ids
    if plan is not None and not plan.logged and plan.last_advice is not None \
            and (ctx.on - plan.last_advice).days < IRRIGATION_MIN_INTERVAL_DAYS:
        # an earlier advice window is still open: no new (repeated) advice, only a reminder
        start = plan.last_advice
        end = plan.last_advice + timedelta(days=IRRIGATION_WINDOW_DAYS)
        params = {"amount": plan.last_amount, "advised_on": start.isoformat(), "window_end": end.isoformat(),
                  "depletion": round(ws.depletion_mm, 1), "raw": round(ws.raw_mm, 1),
                  "next_check": (start + timedelta(days=IRRIGATION_MIN_INTERVAL_DAYS)).isoformat()}
        drivers = [Driver(key="driver.water_deficit", value=round(ws.depletion_mm, 1), unit="mm",
                          source="agroduet-indicators"),
                   Driver(key="driver.irrigation_amount", value=float(plan.last_amount or 0.0), unit="mm",
                          source="agroduet-indicators")]
        rec = _rec(ctx, kind="irrigation", key="rec.irrigation_in_progress", priority=3, target="root_zone",
                   amount=None, confidence=ctx.drought_agreement * (1.0 if ws.from_water_balance else 0.7),
                   params=params, drivers=drivers, limitations=lims + ctx.drought_basis_limitations(full=True),
                   sources=sources)
        return rec.model_copy(update={"window_start": start, "window_end": end})
    rain3, n3 = precip_sum(ctx.daily_fc, ctx.on, 3)
    if rain3 is not None and rain3 >= IRRIGATION_RAIN_SKIP_MM:
        return None
    need = irrigation_need_mm(ws.depletion_mm, ws.taw_mm)
    amount = irrigation_application_mm(need)
    if amount < IRRIGATION_ROUND_MM:
        return None
    if rain3 is None:
        lims.append("limit.no_forecast")
    elif n3 < 3:
        lims.append("limit.forecast_incomplete")
    lims += ctx.drought_basis_limitations(full=True)
    completeness = 0.5 * (1.0 if ws.from_water_balance else 0.7) + 0.5 * (n3 / 3.0)
    params = {"amount": amount, "total": need, "max_application": IRRIGATION_MAX_APPLICATION_MM,
              "interval": IRRIGATION_MIN_INTERVAL_DAYS, "depletion": round(ws.depletion_mm, 1),
              "raw": round(ws.raw_mm, 1),
              "taw": round(ws.taw_mm, 1), "rain_3d": None if rain3 is None else round(rain3, 1),
              "cdi_class": f"drought.{ctx.drought.cdi_class}", "gs": ctx.gs_key, "zadoks": ctx.gs.zadoks}
    drivers = [
        Driver(key="driver.water_deficit", value=round(ws.depletion_mm, 1), unit="mm", source="agroduet-indicators"),
        Driver(key="driver.readily_available_water", value=round(ws.raw_mm, 1), unit="mm", source="agroduet-indicators"),
        Driver(key="driver.total_available_water", value=round(ws.taw_mm, 1), unit="mm", source="agroduet-indicators"),
        Driver(key="driver.irrigation_amount", value=amount, unit="mm", source="agroduet-indicators"),
    ]
    if rain3 is not None:
        drivers.append(Driver(key="driver.forecast_rain_3d", value=round(rain3, 1), unit="mm", source="external"))
    if t7 is not None:
        drivers.append(Driver(key="driver.mean_temperature_7d", value=round(t7, 1), unit="degC", source="external"))
    if need > amount:
        drivers.append(Driver(key="driver.irrigation_need_total", value=need, unit="mm", source="agroduet-indicators"))
    return _rec(ctx, kind="irrigation", key="rec.irrigation" if rain3 is not None else "rec.irrigation_no_forecast",
                priority=1, target="root_zone", amount=amount, confidence=completeness * ctx.drought_agreement,
                params=params, window_days=IRRIGATION_WINDOW_DAYS, drivers=drivers, limitations=lims,
                sources=sources)


def _nitrogen_recommendation(ctx: _Ctx) -> Recommendation | None:
    if not NITROGEN_ZADOKS[0] <= ctx.gs.zadoks <= NITROGEN_ZADOKS[1]:
        return None
    sm_pct = topsoil_moisture_percentile(ctx.daily_ref if ctx.daily_ref is not None else ctx.daily_hist, ctx.on)
    topsoil = sm_pct is not None
    if not topsoil:
        sm_pct = _finite(ctx.drought.soil_moisture_percentile)
    if sm_pct is None:
        return None
    rain5, n5 = precip_sum(ctx.daily_fc, ctx.on, NITROGEN_RAIN_DAYS)
    if rain5 is None:
        return None
    if not (sm_pct < NITROGEN_SM_PERCENTILE_MAX and rain5 < NITROGEN_RAIN_MM):
        return None
    lims = ["limit.nitrogen_rule_heuristic"]
    if not topsoil:
        lims.append("limit.topsoil_proxy_root_zone")
    if n5 < NITROGEN_RAIN_DAYS:
        lims.append("limit.forecast_incomplete")
    lims += ctx.drought_basis_limitations(full=True)
    completeness = 0.5 * (1.0 if topsoil else 0.7) + 0.5 * (n5 / NITROGEN_RAIN_DAYS)
    params = {"sm_pct": round(sm_pct, 1), "rain_5d": round(rain5, 1), "gs": ctx.gs_key, "zadoks": ctx.gs.zadoks,
              "cdi_class": f"drought.{ctx.drought.cdi_class}"}
    drivers = [
        Driver(key="driver.topsoil_moisture_percentile" if topsoil else "driver.soil_moisture_percentile",
               value=round(sm_pct, 1), unit="%", source="agroduet-indicators"),
        Driver(key="driver.forecast_rain_5d", value=round(rain5, 1), unit="mm", source="external"),
    ]
    return _rec(ctx, kind="nitrogen_timing", key="rec.nitrogen_delay", priority=2, target="top_dressing",
                confidence=completeness * ctx.drought_agreement, params=params, window_days=NITROGEN_RAIN_DAYS,
                drivers=drivers, limitations=lims,
                sources=[ctx.weather_id, "agroduet-indicators", "agroduet-gdd"] + ctx.drought_source_ids)


def drought_advice_active(zadoks: int, t7: float | None) -> bool:
    """True while drought advice is meaningful (heuristic): tillering to soft dough
    (:data:`DROUGHT_SCOUT_ZADOKS`) and a 7-day mean air temperature of at least
    :data:`DROUGHT_MIN_TMEAN_C` (unknown temperature counts as active)."""
    in_window = DROUGHT_SCOUT_ZADOKS[0] <= zadoks < DROUGHT_SCOUT_ZADOKS[1]
    return in_window and (t7 is None or t7 >= DROUGHT_MIN_TMEAN_C)


def _drought_scouting_recommendation(ctx: _Ctx) -> Recommendation | None:
    if ctx.drought.cdi_class not in DROUGHT_SCOUT_CLASSES:
        return None
    if not drought_advice_active(ctx.gs.zadoks, mean_temperature(ctx.daily_hist, ctx.on, 7)):
        return None
    params = {"cdi_class": f"drought.{ctx.drought.cdi_class}", "gs": ctx.gs_key, "zadoks": ctx.gs.zadoks,
              "outlook": f"drought.outlook.{ctx.drought.outlook_7d}"}
    return _rec(ctx, kind="scouting", key="rec.scouting_drought", priority=3, target="drought",
                confidence=ctx.completeness["drought"] * ctx.drought_agreement, params=params,
                window_days=SCOUTING_WINDOW_DAYS, drivers=list(ctx.drought.drivers),
                limitations=ctx.drought_basis_limitations(full=True),
                sources=[ctx.weather_id] + ctx.drought_source_ids)


def _drought_completeness(status: DroughtStatus, m1_used: bool) -> float:
    if m1_used:
        return 1.0
    values = [status.spi_1, status.spi_3, status.soil_moisture_percentile, status.water_deficit_mm]
    return sum(1 for v in values if _finite(v) is not None) / len(values)


def static_data_sources() -> list[DataSourceRef]:
    """All provenance records the platform can use (for ``GET /api/v1/datasources``)."""
    refs: list[DataSourceRef] = [weather_source()]
    countries = sorted({s.country for s in config.SITES.values()})
    for country in countries:
        ref = eo_source(country)
        if ref is not None:
            refs.append(ref)
    refs += [NOSTRADAMUS_M1_SOURCE, NOSTRADAMUS_M4_SOURCE, NOSTRADAMUS_IOTO_SOURCE]
    refs += list(AGRODUET_SOURCES.values())
    seen: set[str] = set()
    return [r for r in refs if not (r.id in seen or seen.add(r.id))]


def build_risk_card(field: FieldParcel, on: date, *, lang: str = "en",
                    daily_hist: pd.DataFrame | None = None, hourly_hist: pd.DataFrame | None = None,
                    daily_fc: pd.DataFrame | None = None, hourly_fc: pd.DataFrame | None = None,
                    ndvi: pd.Series | pd.DataFrame | None = None, m1_cdi_class: Any | None = None,
                    m4_scores: Mapping[str, float] | None = None, price_eur_t: float | None = None,
                    treatment_cost_eur_ha: float | None = None, efficacy: float | None = None,
                    today_override: date | None = None,
                    irrigation_log: Mapping[Any, float] | pd.Series | None = None) -> RiskCard:
    """Build the explainable field risk card for ``field`` on ``on`` (contract function).

    Missing inputs are loaded through B1 (weather) and, opt-in, B3 (NDVI) and NOSTRADAMUS product rasters
    (:func:`discover_m4_scores`, :func:`discover_m1_class`; env templates). ``on`` before today means
    replay mode (history cut at ``on``; observed following days as proxy forecast). ``m1_cdi_class``
    overrides the indicator drought class, ``m4_scores`` (``{disease: 0..1}``) override rule scores.
    ``price_eur_t`` / ``treatment_cost_eur_ha`` / ``efficacy`` override the economic defaults of
    :mod:`agroduet.config`; ``today_override`` fixes "today" (tests, reproducible replays).
    ``irrigation_log`` (``{date: mm}``, irrigated plots) replaces the assumed irrigation history
    (:func:`assumed_irrigation`) in the water balance.

    Raises:
        ValueError: ``on`` is in the future or an input is invalid.
        DataUnavailableError: weather history, growth stage or drought status cannot be computed.
    """
    on = _as_date(on)
    now_day = _as_date(today_override) if today_override is not None else today(field)
    if on > now_day:
        raise ValueError(f"date {on} is in the future (today is {now_day}); only past dates and today are supported")
    if price_eur_t is not None and price_eur_t < 0:
        raise ValueError("price_eur_t must be >= 0")
    if treatment_cost_eur_ha is not None and treatment_cost_eur_ha < 0:
        raise ValueError("treatment_cost_eur_ha must be >= 0")
    if efficacy is not None and not 0.0 <= efficacy <= 1.0:
        raise ValueError("efficacy must be within [0, 1]")
    replay = on < now_day
    lang = explain.normalize_lang(lang)
    lat, lon = weather_point(field)

    # --- 1. daily weather: history up to `on`, forecast (live) or observed next days (replay) -------
    #     For replays before 2021 the frame also covers the rest of the 1991-2020 reference period
    #     (drought indicators only; see reference_frame()).
    if daily_hist is None:
        end = min(on + timedelta(days=FORECAST_DAYS_DAILY), now_day) if replay else on
        end = max(end, min(REFERENCE_PERIOD_END, now_day))
        try:
            daily_all = load_daily(lat, lon, CLIMATOLOGY_START, end)
        except Exception as exc:  # noqa: BLE001 - wrap any loader failure for the API
            raise DataUnavailableError(f"daily weather could not be loaded: {exc}") from exc
    else:
        daily_all = daily_hist
    daily_h, daily_after = split_at(daily_all, on)
    if daily_h is None:
        raise DataUnavailableError(f"no daily weather history up to {on}")
    daily_ref = reference_frame(daily_all, on) if replay else daily_h
    proxy_forecast = False
    if daily_fc is not None:
        daily_fc = window_after(daily_fc, on, FORECAST_DAYS_DAILY)
    elif replay:
        daily_fc = window_after(daily_after, on, FORECAST_DAYS_DAILY)
        if daily_fc is None and daily_hist is not None and on + timedelta(days=1) <= now_day:
            try:
                daily_fc = window_after(load_daily(lat, lon, on + timedelta(days=1),
                                                   min(on + timedelta(days=FORECAST_DAYS_DAILY), now_day)),
                                        on, FORECAST_DAYS_DAILY)
            except Exception as exc:  # noqa: BLE001
                log.warning("observed days after %s unavailable: %s", on, exc)
        proxy_forecast = True
    else:
        try:
            daily_fc = window_after(load_forecast_daily(lat, lon, FORECAST_DAYS_DAILY + 1), on, FORECAST_DAYS_DAILY)
        except Exception as exc:  # noqa: BLE001 - forecast is optional
            log.warning("daily forecast unavailable: %s", exc)
            daily_fc = None

    # --- 2. hourly weather --------------------------------------------------------------------------
    if hourly_hist is None:
        h_end = min(on + timedelta(days=FORECAST_DAYS_HOURLY), now_day) if replay else on
        try:
            hourly_all = load_hourly(lat, lon, on - timedelta(days=HOURLY_LOOKBACK_DAYS), h_end)
        except Exception as exc:  # noqa: BLE001 - disease part degrades gracefully
            log.warning("hourly weather unavailable: %s", exc)
            hourly_all = None
    else:
        hourly_all = hourly_hist
    hourly_h, hourly_after = split_at(hourly_all, on)
    if hourly_fc is not None:
        hourly_fc = window_after(hourly_fc, on, FORECAST_DAYS_HOURLY)
    elif replay:
        hourly_fc = window_after(hourly_after, on, FORECAST_DAYS_HOURLY)
        if hourly_fc is None and hourly_hist is not None and on + timedelta(days=1) <= now_day:
            try:
                hourly_fc = window_after(load_hourly(lat, lon, on + timedelta(days=1),
                                                     min(on + timedelta(days=FORECAST_DAYS_HOURLY), now_day)),
                                         on, FORECAST_DAYS_HOURLY)
            except Exception as exc:  # noqa: BLE001
                log.warning("observed hours after %s unavailable: %s", on, exc)
        proxy_forecast = True
    else:
        try:
            hourly_fc = window_after(load_forecast_hourly(lat, lon, FORECAST_DAYS_HOURLY + 1), on,
                                     FORECAST_DAYS_HOURLY)
        except Exception as exc:  # noqa: BLE001
            log.warning("hourly forecast unavailable: %s", exc)
            hourly_fc = None
    if proxy_forecast and daily_fc is None and hourly_fc is None:
        proxy_forecast = False  # nothing was used as a forecast

    # --- 3. optional EO and NOSTRADAMUS products (opt-in discovery, never fatal) ---------------------
    if ndvi is None:
        ndvi = load_ndvi(field, on)
    else:  # replay safety: never let scenes after `on` enter the NDVI anomaly reference
        ndvi = ndvi.loc[np.asarray(_naive_index(ndvi.index) < pd.Timestamp(on) + pd.Timedelta(days=1))]
    if m4_scores is None:
        m4_scores = discover_m4_scores(field, on)
    if m1_cdi_class is None:
        m1_cdi_class = discover_m1_class(field, on)
    ndvi_used = ndvi_contributes(ndvi, on)   # else the NDVI frame is not passed on and not cited as a source

    # --- 4. growth stage, drought, disease ------------------------------------------------------------
    try:
        gs = compute_growth_stage(field, on, daily_h)
    except Exception as exc:  # noqa: BLE001
        raise DataUnavailableError(f"growth stage could not be computed: {exc}") from exc
    plan: IrrigationPlan | None = None
    if field.irrigated:
        if irrigation_log is not None:
            plan = logged_irrigation(irrigation_log, on)
        else:
            try:
                plan = assumed_irrigation(field, on, daily_h)
            except Exception as exc:  # noqa: BLE001 - fall back to the water balance without irrigation
                log.warning("assumed irrigation history unavailable for %s on %s: %s", field.id, on, exc)
                plan = None
    try:
        drought_args = (field, on, daily_ref if daily_ref is not None else daily_h, daily_fc, ndvi if ndvi_used else None)
        if plan is not None:
            dres = compute_drought(*drought_args, irrigation_mm=plan.applications)
        else:
            dres = compute_drought(*drought_args)
    except Exception as exc:  # noqa: BLE001
        raise DataUnavailableError(f"drought status could not be computed: {exc}") from exc
    drought, indicator_class = apply_m1_class(dres.status, m1_cdi_class)
    m1_used = drought.source == "nostradamus-m1"
    drought_lims = list(dres.limitations)
    if m1_used:
        drought_lims.append("limitation.m1_class_used")
    if not dres.limitations:  # B1 limitations not available -> own minimal set
        if _drought_completeness(dres.status, False) < 1.0:
            drought_lims.append("limit.drought_indicators_incomplete")
        if not ndvi_used:
            drought_lims.append("limit.no_ndvi")

    rule_risks: list[DiseaseRisk] = []
    disease_error = False
    if hourly_h is not None:
        try:
            rule_risks = compute_disease_risks(field, on, hourly_h, daily_h, hourly_fc)
        except Exception as exc:  # noqa: BLE001 - degrade to a scouting prompt
            log.warning("disease risks unavailable for %s on %s: %s", field.id, on, exc)
            disease_error = True
    else:
        disease_error = True
    diseases, rule_scores = apply_m4_scores(rule_risks, m4_scores, on)

    # --- 5. fusion context ----------------------------------------------------------------------------
    w_ref = weather_source(daily_all if hasattr(daily_all, "attrs") else None)
    if w_ref.freshness_hours is None:
        newest = _naive_index(daily_h.index).max()
        age_h = (datetime.now(timezone.utc).replace(tzinfo=None) - (newest + pd.Timedelta(days=1))).total_seconds()
        w_ref = w_ref.model_copy(update={"freshness_hours": round(max(0.0, age_h / 3600.0), 1)})
    sources: dict[str, DataSourceRef] = {w_ref.id: w_ref, "agroduet-gdd": AGRODUET_SOURCES["agroduet-gdd"],
                                         "agroduet-indicators": AGRODUET_SOURCES["agroduet-indicators"]}
    drought_source_ids = ["agroduet-indicators"]
    if m1_used:
        sources[NOSTRADAMUS_M1_SOURCE.id] = NOSTRADAMUS_M1_SOURCE
        drought_source_ids.insert(0, NOSTRADAMUS_M1_SOURCE.id)
    if ndvi_used:
        site = config.SITES.get(field.site_id)
        ref = eo_source(site.country if site else "DE")
        if ref is not None:
            sources[ref.id] = ref
            drought_source_ids.append(ref.id)
    if any(d.source == "agroduet-rules" for d in diseases) or rule_scores:
        sources["agroduet-rules"] = AGRODUET_SOURCES["agroduet-rules"]
    if any(d.source == "nostradamus-m4" for d in diseases):
        sources[NOSTRADAMUS_M4_SOURCE.id] = NOSTRADAMUS_M4_SOURCE
    sources["agroduet-economics"] = AGRODUET_SOURCES["agroduet-economics"]

    on_ts = pd.Timestamp(on)
    completeness = {
        "hourly_hist": hourly_coverage(hourly_h, on_ts - pd.Timedelta(days=13), on_ts + pd.Timedelta(days=1)),
        "hourly_fc": hourly_coverage(hourly_fc, on_ts + pd.Timedelta(days=1),
                                     on_ts + pd.Timedelta(days=1 + FORECAST_DAYS_HOURLY)),
        "drought": _drought_completeness(drought, m1_used),
        "growth_stage": 1.0,
    }
    wb_info = dres.details.get("water_balance") if isinstance(dres.details, Mapping) else None
    ks = _finite(wb_info.get("ks")) if isinstance(wb_info, Mapping) else None
    water_stressed = None if ks is None else ks < 1.0 - 1e-9
    factor = drought_yield_factor(drought.cdi_class, gs.zadoks, irrigated=field.irrigated, water_stressed=water_stressed)
    supplied = {"price": price_eur_t, "cost": treatment_cost_eur_ha, "efficacy": efficacy}
    ctx = _Ctx(
        field=field, on=on, lang=lang, replay=replay, gs=gs, drought=drought, indicator_class=indicator_class,
        drought_limitations=drought_lims, drought_details=dres.details, yield_factor=factor,
        yield_pot=yield_potential(field, drought, gs, water_stressed=water_stressed),
        price=float(price_eur_t) if price_eur_t is not None else default_price(field.crop),
        cost=float(treatment_cost_eur_ha) if treatment_cost_eur_ha is not None else default_treatment_cost(),
        efficacy=float(efficacy) if efficacy is not None else float(config.FUNGICIDE_EFFICACY),
        defaulted_economics=tuple(k for k, v in supplied.items() if v is None),
        daily_hist=daily_h, daily_fc=daily_fc, hourly_fc=hourly_fc, completeness=completeness,
        proxy_forecast=proxy_forecast, weather_id=w_ref.id, drought_source_ids=drought_source_ids,
        daily_ref=daily_ref, irrigation=plan, water_stressed=water_stressed,
    )

    # --- 6. recommendations ---------------------------------------------------------------------------
    recs: list[Recommendation] = []
    if gs.label_key == NO_CROP_LABEL_KEY:
        # between the assumed harvest and the next sowing there is no crop to treat, irrigate or fertilise
        recs.append(_no_crop_recommendation(ctx))
    else:
        recs += _disease_recommendations(ctx, diseases, rule_scores)
        if disease_error and not diseases:
            crop_diseases = _crop_has_diseases(field.crop)
            if crop_diseases:
                recs.append(_rec(ctx, kind="scouting", key="rec.scouting_no_data", priority=2, target="diseases",
                                 confidence=0.5 * completeness["drought"], params={},
                                 window_days=SCOUTING_WINDOW_DAYS, limitations=["limit.no_hourly_weather"],
                                 sources=[w_ref.id]))
        for builder in (_irrigation_recommendation, _nitrogen_recommendation, _drought_scouting_recommendation):
            rec = builder(ctx)
            if rec is not None:
                recs.append(rec)
    if not recs:
        recs.append(_rec(ctx, kind="no_action", key="rec.no_action", priority=3,
                         confidence=float(np.mean(list(completeness.values()))) * ctx.drought_agreement,
                         params={"gs": ctx.gs_key, "zadoks": gs.zadoks, "cdi_class": f"drought.{drought.cdi_class}"},
                         drivers=list(drought.drivers), limitations=ctx.drought_basis_limitations(full=True),
                         sources=[w_ref.id, "agroduet-gdd"] + drought_source_ids))
    recs.sort(key=lambda r: (r.priority, _KIND_ORDER.get(r.kind, 9), r.id))

    levels = [d.level for d in diseases] + [drought_overall_level(drought.cdi_class, gs.zadoks,
                                                                  mean_temperature(daily_h, on, 7))]
    overall = max(levels, key=lambda lv: _LEVEL_RANK.get(lv, 0))
    generated = datetime.now(timezone.utc).replace(microsecond=0)
    return RiskCard(
        field_id=field.id, date=on, generated_at=generated, growth_stage=gs, drought=drought,
        diseases=diseases, recommendations=recs, overall_level=overall, data_sources=list(sources.values()),
        offline_valid_until=generated + (REPLAY_CARD_VALIDITY if replay else LIVE_CARD_VALIDITY),
        mode="replay" if replay else "live", version=__version__,
    )


def _no_crop_recommendation(ctx: _Ctx) -> Recommendation:
    """Information item between the assumed harvest and the next sowing (fix of D3): no crop on the field,
    so no fungicide, irrigation or nitrogen decision; the drought class is still reported."""
    params = {"days": POST_RIPE_DAYS, "sowing": next_sowing_date(ctx.field, ctx.on).isoformat(),
              "cdi_class": f"drought.{ctx.drought.cdi_class}"}
    return _rec(ctx, kind="no_action", key="rec.no_crop", priority=3,
                confidence=float(np.mean(list(ctx.completeness.values()))) * ctx.drought_agreement,
                params=params, drivers=list(ctx.drought.drivers),
                limitations=["limit.harvest_assumed"] + ctx.drought_basis_limitations(full=True),
                sources=[ctx.weather_id, "agroduet-gdd"] + ctx.drought_source_ids)


def drought_overall_level(cdi_class: str, zadoks: int, t7: float | None = None) -> str:
    """Contribution of the drought class to the card's ``overall_level`` (heuristic).

    While drought advice is meaningful (:func:`drought_advice_active`: tillering to soft dough and a
    7-day mean temperature >= 5 degC) the class level applies (watch/partial recovery -> moderate,
    warning/alert -> high). Otherwise - seedlings, cold/dormant periods, ripening - it is lowered by one
    level, so that a dormant crop is not flagged "high" without any drought-related action on the card.
    The drought class itself is always shown unchanged.
    """
    level = _DROUGHT_LEVEL.get(cdi_class, "low")
    if drought_advice_active(zadoks, t7):
        return level
    return {"high": "moderate", "moderate": "low"}.get(level, "low")


def _crop_has_diseases(crop: str) -> bool:
    """True if the B2 rules cover at least one disease for ``crop`` (unknown -> assume yes)."""
    try:
        table = _resolve("DISEASES_BY_CROP", "agroduet.disease.rules", "agroduet.disease")
    except DependencyUnavailableError:
        return True
    return bool(table.get(crop, True))
