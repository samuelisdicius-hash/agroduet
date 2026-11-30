# SPDX-License-Identifier: Apache-2.0
"""Drought indicators and the field-level drought status of AgroDuet.

Indicators (all computed by AgroDuet from open data until NOSTRADAMUS M1 delivers its CDI):

* SPI-1 / SPI-3 (30 / 90-day daily SPI, ``agroduet.drought.spi``);
* root-zone (0-100 cm) soil-moisture percentile vs. the same day of year +-15 days in 1991-2020
  (ERA5-Land layers via Open-Meteo);
* NDVI anomaly (z-score) from Sentinel-2 (NOSTRADAMUS Data Cube, module B3) as a proxy for the fAPAR
  anomaly used by EDO;
* FAO-56 single-coefficient root-zone water balance (Allen, Pereira, Raes & Smith 1998, FAO Irrigation
  and Drainage Paper 56, ch. 6 and 8; Kc from Table 12, stage lengths from Table 11).

Classification follows the European Drought Observatory Combined Drought Indicator, version 4.1.1
(EDO indicator factsheet "Combined Drought Indicator (CDI)", last update 2026-07-24, Tables 1, 2a-2c),
which builds on Sepulcre-Canto et al. (2012, NHESS 12:3519-3531) and the revision by Cammalleri et al.
(2021, NHESS 21:481-495). The decision table (previous class x current indicator states) is implemented
in :func:`classify_cdi`. Verified differences to a simple nested scheme ("Warning = Watch AND soil
moisture; Alert = Warning AND vegetation"):

* ALERT requires a vegetation anomaly <= -1 together with a precipitation deficit, a soil-moisture
  deficit or an ongoing drought - not necessarily a prior WARNING (Cammalleri et al. 2021, Sect. 2.2:
  "ALERT ... (zSPI = 1 & zfAPAR < -1)").
* A soil-moisture anomaly <= -1 alone raises WARNING unless precipitation is clearly wet
  (SPI-1 > 0.5 and SPI-3 > 0) (factsheet Table 2a, column C).
* Persistence: an ongoing WARNING / ALERT is kept while the anomaly stays <= -0.5; between -0.5 and 0
  the EDO "temporary soil-moisture / vegetation recovery" classes apply. AgroDuet's data model has one
  class for both: ``partial_recovery``. Their transition rules are identical, so nothing is lost.
* Negative vegetation anomalies are ignored when SPI-1 > 1 (excess moisture, CDI v4.1) and outside the
  crop's active season (EDO uses crop masks).

Adaptations (heuristic, to be calibrated with DLG / ECoE observations in Sprint 3): EDO works on dekads
with standardised (z) soil-moisture anomalies from LISFLOOD and fAPAR anomalies; AgroDuet evaluates the
same table every 10 days on a daily-resolution record, converts the empirical soil-moisture percentile
to a normal score (z = Phi^-1(percentile/100), i.e. percentile 15.9 ~ z -1) and uses the Sentinel-2 NDVI
anomaly as the vegetation input.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field as dc_field
from datetime import date
from typing import Any, Literal

import numpy as np
import pandas as pd
from scipy import stats

from ..models import DroughtStatus, Driver, FieldParcel
from .spi import spi as compute_spi

__all__ = [
    "DROUGHT_CLASSES",
    "CropParameters",
    "DroughtAssessment",
    "assess_drought",
    "classify_cdi",
    "crop_parameters",
    "detect_climate",
    "drought_class_from_m1",
    "drought_status",
    "forecast_outlook",
    "indicator_series",
    "kc_series",
    "ndvi_anomaly_z",
    "ndvi_climatology",
    "root_zone_soil_moisture",
    "season_sowing_date",
    "soil_moisture_percentile",
    "water_balance",
]

DROUGHT_CLASSES: tuple[str, ...] = ("normal", "watch", "warning", "alert", "partial_recovery", "recovery")
_ONGOING = frozenset({"watch", "warning", "alert", "partial_recovery"})

SPI1_DAYS = 30
SPI3_DAYS = 90
CALIB_START, CALIB_END = "1991-01-01", "2020-12-31"
CLIM_YEARS = (1991, 2020)
SM_LAYER_THICKNESS_CM: dict[str, float] = {"sm_0_7": 7.0, "sm_7_28": 21.0, "sm_28_100": 72.0}
SM_SMOOTH_DAYS = 10            # dekadal mean, as EDO works on 10-day periods
CDI_STEP_DAYS = 10             # one CDI evaluation per 10 days ...
CDI_SPINUP_STEPS = 36          # ... over the preceding ~12 months to establish the previous class
MAX_DATA_LAG_DAYS = 10         # an indicator value older than this is treated as unavailable
NDVI_MAX_AGE_DAYS = 16         # a Sentinel-2 NDVI observation is used for up to 16 days
NDVI_SEASON_START_DAYS = 30    # heuristic: crop canopy not evaluated in the first 30 days after sowing
OUTLOOK_Z = 0.5                # heuristic threshold of the standardised 7-day forecast water balance
WINTER_TMEAN_TEMPERATE_C = 5.0  # heuristic: mean Dec-Feb temperature below this = cold-winter climate

# i18n keys of caveats (to be translated by the engine / PWA owners)
LIM_SHORT_CLIM = "limitation.short_climatology"
LIM_SPI_NA = "limitation.spi_unavailable"
LIM_SM_NA = "limitation.soil_moisture_unavailable"
LIM_DATA_LAG = "limitation.data_lag"
LIM_NDVI_NA = "limitation.ndvi_unavailable"
LIM_NDVI_SEASON = "limitation.ndvi_out_of_season"
LIM_NDVI_WET = "limitation.ndvi_excluded_wet"
LIM_NDVI_SHORT = "limitation.ndvi_short_record"
LIM_NO_FC = "limitation.no_forecast"
LIM_FC_NOCLIM = "limitation.outlook_no_climatology"
LIM_NO_CAPACITY = "limitation.no_soil_capacity"
LIM_NO_ET0 = "limitation.no_et0"
LIM_WB_INIT = "limitation.wb_initial_fc"
LIM_REANALYSIS = "limitation.reanalysis_not_insitu"
LIM_CDI_ADAPTED = "limitation.cdi_adapted_from_edo"
LIM_M1_USED = "limitation.m1_class_used"


# =====================================================================================================
# helpers
# =====================================================================================================
def _ts(value: Any) -> pd.Timestamp:
    return pd.Timestamp(value).normalize()


def _daily_frame(daily: pd.DataFrame) -> pd.DataFrame:
    if not isinstance(daily, pd.DataFrame) or not isinstance(daily.index, pd.DatetimeIndex):
        raise TypeError("daily data must be a DataFrame with a DatetimeIndex")
    d = daily.copy()
    d.index = d.index.normalize()
    d = d[~d.index.duplicated(keep="first")].sort_index()
    return d


def _doy365(index: pd.DatetimeIndex) -> np.ndarray:
    """Day of year on a 365-day calendar (29 Feb shares 28 Feb's day 59; 1 Mar is always 60)."""
    doy = index.day_of_year.to_numpy().astype(int)
    leap_after_feb = index.is_leap_year & (index.month > 2)
    return np.where(leap_after_feb, doy - 1, doy)


def _circular_window(day: int, half_width: int) -> np.ndarray:
    return ((np.arange(day - half_width, day + half_width + 1) - 1) % 365) + 1


def _latest(series: pd.Series | None, t: pd.Timestamp, max_lag_days: int) -> tuple[float | None, pd.Timestamp | None]:
    """Latest finite value at a date in [t - max_lag_days, t]."""
    if series is None or series.empty:
        return None, None
    window = series.loc[(series.index <= t) & (series.index >= t - pd.Timedelta(days=max_lag_days))].dropna()
    if window.empty:
        return None, None
    return float(window.iloc[-1]), window.index[-1]


def _pct_to_z(pct: float | None) -> float | None:
    if pct is None or not math.isfinite(pct):
        return None
    p = min(max(pct / 100.0, 1e-6), 1.0 - 1e-6)
    return float(stats.norm.ppf(p))


def _finite(x: float | None) -> float | None:
    return None if x is None or not math.isfinite(float(x)) else float(x)


# =====================================================================================================
# soil moisture
# =====================================================================================================
def root_zone_soil_moisture(daily: pd.DataFrame) -> pd.Series:
    """Depth-weighted 0-100 cm volumetric soil moisture (m3/m3) from the three ERA5-Land layers.

    Weights are the layer thicknesses 7, 21 and 72 cm; a day with any layer missing is NaN.
    """
    d = _daily_frame(daily)
    missing = [c for c in SM_LAYER_THICKNESS_CM if c not in d.columns]
    if missing:
        return pd.Series(np.nan, index=d.index, name="sm_root_0_100")
    total = sum(SM_LAYER_THICKNESS_CM.values())
    rz = sum(d[c] * w for c, w in SM_LAYER_THICKNESS_CM.items()) / total
    rz.name = "sm_root_0_100"
    return rz


def soil_moisture_percentile(sm: pd.Series, clim_years: tuple[int, int] = CLIM_YEARS, window_days: int = 15,
                             min_years: int = 10) -> pd.Series:
    """Empirical percentile (0-100) of each value vs. the same day of year +-``window_days`` days.

    The reference sample consists of all values of ``clim_years`` (inclusive) whose day of year lies
    within the circular window. Percentile = mean of the strict and weak percentile of score
    (``scipy.stats.percentileofscore(kind="mean")``), so ties count half and the result is in [0, 100].
    NaN where the reference sample covers fewer than ``min_years`` years.
    """
    if not isinstance(sm.index, pd.DatetimeIndex):
        raise TypeError("sm must have a DatetimeIndex")
    s = pd.to_numeric(sm, errors="coerce").astype("float64")
    s.index = s.index.normalize()
    s = s[~s.index.duplicated(keep="first")].sort_index()
    doy = _doy365(s.index)
    years = s.index.year.to_numpy()
    values = s.to_numpy()
    in_clim = (years >= clim_years[0]) & (years <= clim_years[1]) & np.isfinite(values)
    clim_vals: dict[int, np.ndarray] = {}
    clim_years_by_doy: dict[int, np.ndarray] = {}
    for d in range(1, 366):
        sel = in_clim & (doy == d)
        clim_vals[d] = values[sel]
        clim_years_by_doy[d] = years[sel]
    out = np.full(values.shape, np.nan)
    for d in range(1, 366):
        targets = np.flatnonzero((doy == d) & np.isfinite(values))
        if targets.size == 0:
            continue
        win = _circular_window(d, window_days)
        sample = np.concatenate([clim_vals[w] for w in win])
        n_years = np.unique(np.concatenate([clim_years_by_doy[w] for w in win])).size
        if sample.size == 0 or n_years < min_years:
            continue
        sample.sort()
        x = values[targets]
        lo = np.searchsorted(sample, x, side="left")
        hi = np.searchsorted(sample, x, side="right")
        out[targets] = 100.0 * (lo + hi) / (2.0 * sample.size)
    return pd.Series(out, index=s.index, name="soil_moisture_percentile")


# =====================================================================================================
# NDVI anomaly
# =====================================================================================================
def _ndvi_series(ndvi: pd.Series | pd.DataFrame) -> pd.Series:
    if isinstance(ndvi, pd.DataFrame):
        df = ndvi
        if "valid_fraction" in df.columns:  # heuristic: drop mostly-cloudy scenes
            df = df.loc[pd.to_numeric(df["valid_fraction"], errors="coerce").fillna(0) >= 0.5]
        col = "ndvi_mean" if "ndvi_mean" in df.columns else df.columns[0]
        ndvi = df[col]
    if not isinstance(ndvi.index, pd.DatetimeIndex):
        raise TypeError("ndvi must have a DatetimeIndex")
    s = pd.to_numeric(ndvi, errors="coerce").astype("float64").dropna()
    s.index = s.index.normalize()
    s = s.groupby(level=0).mean().sort_index()  # several scenes per day -> daily mean
    s.index.name = "date"
    return s


NDVI_STD_FLOOR = 0.05   # heuristic: NDVI noise level; avoids huge z from small, low-variance samples
NDVI_MIN_OBS = 5        # heuristic: minimum reference observations for an NDVI anomaly


def ndvi_climatology(ndvi: pd.Series | pd.DataFrame, window_days: int = 15, min_years: int = 3,
                     min_obs: int = NDVI_MIN_OBS) -> pd.DataFrame:
    """Per day-of-year (1..365) NDVI mean / std (ddof=1) / n / n_years from all observations within
    +-``window_days`` days (circular). Rows with fewer than ``min_years`` years or ``min_obs`` observations
    have NaN mean/std."""
    s = _ndvi_series(ndvi)
    doy = _doy365(s.index)
    years = s.index.year.to_numpy()
    vals = s.to_numpy()
    rows = []
    for d in range(1, 366):
        win = _circular_window(d, window_days)
        sel = np.isin(doy, win)
        sample = vals[sel]
        n_years = int(np.unique(years[sel]).size)
        ok = n_years >= min_years and sample.size >= max(2, min_obs)
        rows.append({"doy": d, "mean": float(sample.mean()) if ok else np.nan,
                     "std": float(sample.std(ddof=1)) if ok else np.nan, "n": int(sample.size), "n_years": n_years})
    return pd.DataFrame(rows).set_index("doy")


def ndvi_anomaly_z(ndvi: pd.Series | pd.DataFrame, clim: pd.DataFrame | None = None, window_days: int = 15,
                   min_years: int = 3, min_obs: int = NDVI_MIN_OBS, std_floor: float = NDVI_STD_FLOOR) -> pd.Series:
    """Standardised NDVI anomaly per observation date: ``z = (ndvi - mean) / max(std, std_floor)``.

    * ``clim`` given (index day-of-year 1..365, columns ``mean`` and ``std``; optional ``n_years``):
      reference statistics for the observation's day of year.
    * ``clim`` None: leave-one-year-out reference from the series itself - observations of *other* years
      within +-``window_days`` days of the same day of year (>= ``min_years`` years and >= ``min_obs``
      observations, else NaN).

    Heuristics / limitations: ``std_floor`` = 0.05 NDVI units (approximate observation noise) prevents
    extreme z-scores from small, low-variance reference samples (observed on the 2020-2024 Sentinel-2
    fixture: |z| > 10 without the floor). A per-field NDVI reference mixes crops of the rotation and, with
    the Data Cube archive (2020-2024), covers only ~5 years.
    """
    s = _ndvi_series(ndvi)
    doy = _doy365(s.index)
    vals = s.to_numpy()
    out = np.full(vals.shape, np.nan)
    if clim is not None:
        mean = clim["mean"].reindex(range(1, 366)).to_numpy()
        std = clim["std"].reindex(range(1, 366)).to_numpy()
        ok_years = (clim["n_years"].reindex(range(1, 366)).to_numpy() >= min_years) if "n_years" in clim.columns else np.ones(365, bool)
        m, sd, ok = mean[doy - 1], std[doy - 1], ok_years[doy - 1]
        with np.errstate(invalid="ignore", divide="ignore"):
            out = np.where(ok & np.isfinite(sd), (vals - m) / np.maximum(sd, std_floor), np.nan)
    else:
        years = s.index.year.to_numpy()
        for i in range(vals.size):
            sel = np.isin(doy, _circular_window(int(doy[i]), window_days)) & (years != years[i])
            sample = vals[sel]
            if np.unique(years[sel]).size < min_years or sample.size < max(2, min_obs):
                continue
            out[i] = (vals[i] - sample.mean()) / max(float(sample.std(ddof=1)), std_floor)
    return pd.Series(out, index=s.index, name="ndvi_anomaly_z")


# =====================================================================================================
# FAO-56 single-coefficient water balance
# =====================================================================================================
@dataclass(frozen=True)
class CropParameters:
    """FAO-56 crop coefficients and stage lengths (days: initial, development, mid-season, late)."""
    kc_ini: float
    kc_mid: float
    kc_end: float
    stage_days: tuple[int, int, int, int]
    source: str

    @property
    def season_days(self) -> int:
        return int(sum(self.stage_days))


_IDAHO_WW = (160, 75, 75, 25)  # FAO-56 Table 11, "Winter Wheat ... October, Idaho, USA" (335 d)


def _scaled(stages: tuple[int, int, int, int], total: int) -> tuple[int, int, int, int]:
    f = total / sum(stages)
    s = [int(round(x * f)) for x in stages]
    s[0] += total - sum(s)
    return tuple(s)  # type: ignore[return-value]


def crop_parameters(crop: str, climate: Literal["temperate", "mediterranean"] = "temperate") -> CropParameters:
    """Kc (FAO-56 Table 12) and stage lengths (FAO-56 Table 11) for AgroDuet crops.

    Kc_mid 1.15 for small grains and 1.20 for maize, Kc_end 0.25 (machine-harvested small grains) and
    0.35 (maize dried in the field) and the cereal Kc_ini 0.3 are FAO-56 Table 12 values; winter wheat
    Kc_ini 0.4 ("with frozen soils") / 0.7 ("with non-frozen soils"). Heuristics (to be calibrated with
    DLG / ECoE observations in Sprint 3): the same winter-wheat Kc_ini is used for winter barley (no
    winter-barley row in FAO-56); temperate winter-cereal stage lengths use the proportions of the FAO-56
    Idaho winter-wheat row scaled to 295 d (wheat) / 290 d (barley), i.e. harvest late July / mid-July
    for Central Germany.
    """
    if crop == "winter_wheat":
        if climate == "mediterranean":
            return CropParameters(0.7, 1.15, 0.25, (30, 140, 40, 30), "FAO-56 T12 (non-frozen soils), T11 'Mediterranean, Nov' 240 d")
        return CropParameters(0.4, 1.15, 0.25, _scaled(_IDAHO_WW, 295), "FAO-56 T12 (frozen soils), T11 Idaho proportions scaled to 295 d (heuristic)")
    if crop == "winter_barley":
        if climate == "mediterranean":
            return CropParameters(0.7, 1.15, 0.25, (20, 50, 60, 30), "FAO-56 T12 barley + winter-wheat Kc_ini (heuristic), T11 'Calif. Desert, Dec' 160 d")
        return CropParameters(0.4, 1.15, 0.25, _scaled(_IDAHO_WW, 290), "FAO-56 T12 barley + winter-wheat Kc_ini (heuristic), T11 Idaho proportions scaled to 290 d (heuristic)")
    if crop == "spring_barley":
        return CropParameters(0.3, 1.15, 0.25, (20, 25, 60, 30), "FAO-56 T12 barley, T11 'March/April, 35-45 deg L' 135 d")
    if crop == "grain_maize":
        return CropParameters(0.3, 1.20, 0.35, (30, 40, 50, 50), "FAO-56 T12 maize (grain, field-dried), T11 'April, Idaho' 170 d")
    raise ValueError(f"unknown crop {crop!r}")


def detect_climate(daily: pd.DataFrame) -> Literal["temperate", "mediterranean"]:
    """Heuristic climate switch for crop calendars: mean Dec-Feb ``tmean`` < 5 degC -> temperate (cold winter)."""
    if "tmean" not in daily.columns:
        return "temperate"
    t = pd.to_numeric(daily["tmean"], errors="coerce")
    winter = t[t.index.month.isin([12, 1, 2])].dropna()
    if winter.size < 60:
        return "temperate"
    return "temperate" if float(winter.mean()) < WINTER_TMEAN_TEMPERATE_C else "mediterranean"


def kc_series(crop: str, sowing: date, index: pd.DatetimeIndex, climate: Literal["temperate", "mediterranean"] = "temperate") -> pd.DataFrame:
    """Daily Kc (FAO-56 eq. 66 linear interpolation) and stage label for each date in ``index``.

    Stages: ``init``, ``dev``, ``mid``, ``late``; ``post`` after harvest (Kc_end kept - heuristic for
    stubble / bare soil) and ``pre`` before sowing (Kc_end, not used by the water balance).
    """
    cp = crop_parameters(crop, climate)
    l1, l2, l3, l4 = cp.stage_days
    k = (pd.DatetimeIndex(index).normalize() - _ts(sowing)).days.to_numpy().astype(float)
    kc = np.full(k.shape, cp.kc_end)
    stage = np.full(k.shape, "post", dtype=object)
    m_ini = (k >= 0) & (k < l1)
    m_dev = (k >= l1) & (k < l1 + l2)
    m_mid = (k >= l1 + l2) & (k < l1 + l2 + l3)
    m_late = (k >= l1 + l2 + l3) & (k < l1 + l2 + l3 + l4)
    kc[m_ini] = cp.kc_ini
    kc[m_dev] = cp.kc_ini + (k[m_dev] - l1) / l2 * (cp.kc_mid - cp.kc_ini)
    kc[m_mid] = cp.kc_mid
    kc[m_late] = cp.kc_mid + (k[m_late] - (l1 + l2 + l3)) / l4 * (cp.kc_end - cp.kc_mid)
    stage[m_ini], stage[m_dev], stage[m_mid], stage[m_late] = "init", "dev", "mid", "late"
    stage[k < 0] = "pre"
    return pd.DataFrame({"kc": kc, "stage": stage}, index=pd.DatetimeIndex(index, name="date"))


def water_balance(daily: pd.DataFrame, field_capacity_mm: float, crop: str, sowing: date, *, p: float = 0.55,
                  initial_depletion_mm: float = 0.0, climate: Literal["temperate", "mediterranean"] | None = None,
                  irrigation_mm: pd.Series | None = None, end: date | None = None) -> pd.DataFrame:
    """FAO-56 single-coefficient daily root-zone water balance from ``sowing`` (to ``end`` if given).

    * TAW = ``field_capacity_mm`` (plant-available water of the root zone, ``FieldParcel.
      soil_field_capacity_mm``), constant (no root growth - simplification); RAW = p * TAW, p = 0.55
      (FAO-56 Table 22 for wheat / barley / maize, no ETc adjustment).
    * Ks = 1 if Dr <= RAW else (TAW - Dr) / ((1 - p) TAW)  (FAO-56 eq. 84), using the depletion at the end
      of the previous day for the day's ET (FAO-56 ch. 8); the reported ``ks`` is the end-of-day value.
    * Dr_i = Dr_(i-1) - P_i - I_i + ETc,adj_i + DP_i (FAO-56 eq. 85) with runoff = 0 and capillary rise = 0
      (simplifications), deep percolation DP when water exceeds field capacity, Dr limited to [0, TAW].
    * Initial depletion at sowing defaults to 0 (profile at field capacity) - an assumption that
      underestimates deficits after a dry autumn; pass ``initial_depletion_mm`` if known.
    * Days with missing precipitation or ET0 keep the previous depletion (flag ``data_gap``).

    Returns columns ``depletion_mm, taw_mm, raw_mm, ks`` (contract) plus ``kc, stage, precip_mm,
    irrigation_mm, et0_mm, etc_mm (Kc*ET0), eta_mm (Ks*Kc*ET0), dp_mm, data_gap``.
    """
    if not field_capacity_mm or field_capacity_mm <= 0:
        raise ValueError("field_capacity_mm must be > 0")
    if not 0.0 < p < 1.0:
        raise ValueError("p must be in (0, 1)")
    d = _daily_frame(daily)
    for col in ("precip", "et0"):
        if col not in d.columns:
            raise ValueError(f"daily data needs column {col!r}")
    climate = climate or detect_climate(d)
    d = d.loc[d.index >= _ts(sowing)]
    if end is not None:
        d = d.loc[d.index <= _ts(end)]
    taw = float(field_capacity_mm)
    raw = p * taw
    if not 0.0 <= initial_depletion_mm <= taw:
        raise ValueError("initial_depletion_mm must be within [0, TAW]")
    kc = kc_series(crop, sowing, d.index, climate)
    irr = (irrigation_mm.reindex(d.index).fillna(0.0).to_numpy(dtype=float)
           if irrigation_mm is not None else np.zeros(len(d)))
    precip = pd.to_numeric(d["precip"], errors="coerce").to_numpy(dtype=float)
    et0 = pd.to_numeric(d["et0"], errors="coerce").to_numpy(dtype=float)
    n = len(d)
    cols = {name: np.full(n, np.nan) for name in ("etc_mm", "eta_mm", "dp_mm", "depletion_mm", "ks")}
    gap = np.zeros(n, dtype=bool)

    def ks_of(dr: float) -> float:
        return 1.0 if dr <= raw else max(0.0, min(1.0, (taw - dr) / ((1.0 - p) * taw)))

    dr = float(initial_depletion_mm)
    kc_vals = kc["kc"].to_numpy()
    for i in range(n):
        if not (math.isfinite(precip[i]) and math.isfinite(et0[i])):
            gap[i] = True
            cols["depletion_mm"][i] = dr
            cols["ks"][i] = ks_of(dr)
            continue
        etc = kc_vals[i] * et0[i]
        eta = ks_of(dr) * etc
        new = dr - precip[i] - irr[i] + eta
        dp = 0.0
        if new < 0.0:
            dp = -new
            new = 0.0
        elif new > taw:  # cannot extract more than the remaining available water
            eta -= new - taw
            new = taw
        cols["etc_mm"][i], cols["eta_mm"][i], cols["dp_mm"][i] = etc, eta, dp
        cols["depletion_mm"][i], cols["ks"][i] = new, ks_of(new)
        dr = new
    out = pd.DataFrame({
        "depletion_mm": cols["depletion_mm"], "taw_mm": taw, "raw_mm": raw, "ks": cols["ks"],
        "kc": kc_vals, "stage": kc["stage"].to_numpy(), "precip_mm": precip, "irrigation_mm": irr,
        "et0_mm": et0, "etc_mm": cols["etc_mm"], "eta_mm": cols["eta_mm"], "dp_mm": cols["dp_mm"],
        "data_gap": gap,
    }, index=pd.DatetimeIndex(d.index, name="date"))
    out.attrs.update({"crop": crop, "climate": climate, "sowing": str(sowing), "p": p,
                      "initial_depletion_mm": float(initial_depletion_mm),
                      "crop_parameters": crop_parameters(crop, climate).source})
    return out


# =====================================================================================================
# EDO Combined Drought Indicator (CDI v4.1.1 decision table)
# =====================================================================================================
def _sm_persistence(m: float, otherwise: str) -> str:
    """Previous WARNING (factsheet Table 2a, row 4): keep it while z_SM <= -0.5; (-0.5, 0] -> temporary
    soil-moisture recovery (AgroDuet ``partial_recovery``); > 0 -> ``otherwise``."""
    if m <= -0.5:
        return "warning"
    if m <= 0.0:
        return "partial_recovery"
    return otherwise


def _veg_persistence(f: float, otherwise: str) -> str:
    """Previous ALERT (Table 2a, row 6): keep it while z_veg <= -0.5; (-0.5, 0] -> temporary vegetation
    recovery (``partial_recovery``); > 0 or excluded -> ``otherwise``."""
    if f <= -0.5:
        return "alert"
    if f <= 0.0:
        return "partial_recovery"
    return otherwise


def classify_cdi(spi_3: float | None, spi_1: float | None, sm_pct: float | None, ndvi_z: float | None,
                 prev_class: str | None = None) -> str:
    """Combined Drought Indicator class for one evaluation period (EDO CDI v4.1.1, Table 2a).

    Inputs: ``spi_3`` / ``spi_1`` (SPI-3 / SPI-1), ``sm_pct`` (root-zone soil-moisture percentile 0-100,
    converted to a normal score z_SM), ``ndvi_z`` (vegetation anomaly z, proxy for fAPAR anomaly),
    ``prev_class`` (class of the previous 10-day period; None = ``normal``).

    * z_SPI = 1 if SPI-1 < -2 or SPI-3 < -1; "wet" = SPI-1 > 0.5 and SPI-3 > 0.
    * Soil-moisture / vegetation deficits: z <= -1.
    * Missing (None/NaN) soil-moisture or vegetation inputs are treated like EDO's masked inputs
      (Tables 2b / 2c: they can neither trigger nor sustain a class); missing SPI counts as not dry and
      not wet. Negative vegetation anomalies are ignored when SPI-1 > 1 (CDI v4.1).

    Reading of two ambiguous cells of the factsheet table (interpretation, documented): column C prints
    ``(SPI-1>0.5) AND (SPI-3>0)`` and ``!(SPI-1>0.5) AND (SPI-3>0)``; the second is read as the complement
    of the first (the only reading that keeps the table exhaustive). Column C, row 6 prints the vegetation
    sub-range ``(-0.5;0]`` twice; it is read like column F (<= -0.5 alert, (-0.5, 0] temporary recovery,
    > 0 warning).

    Returns one of ``normal, watch, warning, alert, partial_recovery, recovery``.
    """
    prev = prev_class or "normal"
    if prev not in DROUGHT_CLASSES:
        raise ValueError(f"unknown previous class {prev_class!r}")
    s1 = _finite(spi_1)
    s3 = _finite(spi_3)
    m = _pct_to_z(_finite(sm_pct))
    f = _finite(ndvi_z)
    m = math.inf if m is None else m
    f = math.inf if f is None else f
    if s1 is not None and s1 > 1.0 and f < 0.0:
        f = math.inf  # CDI v4.1: negative fAPAR anomalies excluded under excessive moisture
    dry_spi = (s1 is not None and s1 < -2.0) or (s3 is not None and s3 < -1.0)
    wet_spi = s1 is not None and s3 is not None and s1 > 0.5 and s3 > 0.0
    dry_sm = m <= -1.0
    dry_veg = f <= -1.0

    if dry_veg:                                   # columns D, E, G, H
        if dry_spi or dry_sm:
            return "alert"
        return "alert" if prev in _ONGOING else "normal"
    if dry_spi:
        if dry_sm:                                # column F
            return _veg_persistence(f, "warning") if prev == "alert" else "warning"
        if prev == "warning":                     # column B
            return _sm_persistence(m, "watch")
        if prev == "alert":
            return _veg_persistence(f, "watch")
        return "watch"
    if dry_sm:                                    # column C
        if prev in ("normal", "recovery"):
            return "normal" if wet_spi else "warning"
        if prev == "alert":
            return _veg_persistence(f, "warning")
        return "warning"
    # column A: no deficit at all
    if prev in ("normal", "recovery"):
        return "normal"
    if prev == "warning":
        return _sm_persistence(m, "recovery")
    if prev == "alert":
        return _veg_persistence(f, "recovery")
    return "recovery"                             # previous watch / partial_recovery


_EDO_LEVELS = {0: "normal", 1: "watch", 2: "warning", 3: "alert", 4: "recovery", 5: "partial_recovery", 6: "partial_recovery"}
_CLASS_ALIASES = {
    "no_drought": "normal", "none": "normal", "full_recovery": "recovery",
    "temporary_soil_moisture_recovery": "partial_recovery", "temporary_sm_recovery": "partial_recovery",
    "temp_sm_recovery": "partial_recovery", "temporary_vegetation_recovery": "partial_recovery",
    "temporary_fapar_recovery": "partial_recovery", "temp_vegetation_recovery": "partial_recovery",
}


def drought_class_from_m1(value: str | int | float) -> str:
    """Map a NOSTRADAMUS M1 / EDO CDI class to AgroDuet's ``DroughtClass``.

    Accepts AgroDuet class names, EDO class names, or EDO map levels 0-6 (factsheet Table 1: 0 no drought,
    1 watch, 2 warning, 3 alert, 4 recovery, 5 temporary soil-moisture recovery, 6 temporary vegetation
    recovery). The actual M1 output encoding is not yet published to applicants - adapter to be confirmed
    at onboarding.
    """
    if isinstance(value, (bool, np.bool_)):
        raise ValueError(f"invalid CDI class {value!r}")
    if isinstance(value, (int, np.integer)) or (isinstance(value, (float, np.floating)) and float(value).is_integer()):
        level = int(value)
        if level in _EDO_LEVELS:
            return _EDO_LEVELS[level]
        raise ValueError(f"unknown EDO CDI level {value!r}")
    if isinstance(value, str):
        key = value.strip().lower().replace(" ", "_").replace("-", "_").replace(".", "")
        key = _CLASS_ALIASES.get(key, key)
        if key in DROUGHT_CLASSES:
            return key
    raise ValueError(f"unknown CDI class {value!r}")


# =====================================================================================================
# forecast outlook
# =====================================================================================================
def forecast_outlook(daily_hist: pd.DataFrame, forecast_daily: pd.DataFrame, on: date, horizon_days: int = 7,
                     clim_years: tuple[int, int] = CLIM_YEARS) -> tuple[str, dict[str, Any]] | None:
    """7-day outlook from the forecast climatic water balance B = sum(P - ET0).

    B is standardised against the same calendar window in each year of ``clim_years`` of ``daily_hist``:
    z >= +0.5 -> ``improving``, z <= -0.5 -> ``worsening``, else ``stable`` (heuristic thresholds). Without
    >= 10 climatological years a heuristic absolute rule is used (mean daily B > +1 mm improving,
    < -2 mm worsening). Returns None if fewer than 3 forecast days with P and ET0 exist on/after ``on``.
    """
    if forecast_daily is None or forecast_daily.empty or not {"precip", "et0"} <= set(forecast_daily.columns):
        return None
    fc = _daily_frame(forecast_daily)
    fc = fc.loc[fc.index >= _ts(on), ["precip", "et0"]].dropna().iloc[:horizon_days]
    if len(fc) < 3:
        return None
    n = len(fc)
    balance = float((fc["precip"] - fc["et0"]).sum())
    info: dict[str, Any] = {"balance_mm": balance, "days": n, "start": str(fc.index[0].date())}
    hist = _daily_frame(daily_hist)
    sums = []
    if {"precip", "et0"} <= set(hist.columns):
        start = fc.index[0]
        for year in range(clim_years[0], clim_years[1] + 1):
            try:
                s0 = start.replace(year=year)
            except ValueError:
                s0 = pd.Timestamp(year, 2, 28)
            w = hist.loc[(hist.index >= s0) & (hist.index < s0 + pd.Timedelta(days=n)), ["precip", "et0"]]
            if len(w) == n and w.notna().all().all():
                sums.append(float((w["precip"] - w["et0"]).sum()))
    if len(sums) >= 10:
        mu, sd = float(np.mean(sums)), float(np.std(sums, ddof=1))
        z = (balance - mu) / sd if sd > 1e-9 else 0.0
        info.update({"clim_mean_mm": mu, "clim_sd_mm": sd, "z": z, "clim_years": len(sums), "method": "standardised"})
        outlook = "improving" if z >= OUTLOOK_Z else "worsening" if z <= -OUTLOOK_Z else "stable"
    else:
        per_day = balance / n
        info.update({"method": "absolute_heuristic", "mean_daily_balance_mm": per_day})
        outlook = "improving" if per_day > 1.0 else "worsening" if per_day < -2.0 else "stable"
    return outlook, info


def indicator_series(daily_hist: pd.DataFrame) -> pd.DataFrame:
    """Daily SPI-1, SPI-3 and root-zone soil-moisture percentile for a whole record, computed exactly as
    in :func:`drought_status` (SPI calibrated 1991-2020; percentile of the 10-day mean 0-100 cm soil
    moisture vs. 1991-2020 +-15 days). Intended for time-series views (one call instead of one
    ``drought_status`` per day). Columns: ``spi_1, spi_3, soil_moisture_percentile, sm_root_0_100``."""
    hist = _daily_frame(daily_hist)
    precip = pd.to_numeric(hist["precip"], errors="coerce")
    out = pd.DataFrame(index=hist.index)
    out["spi_1"] = compute_spi(precip, SPI1_DAYS, CALIB_START, CALIB_END).reindex(hist.index)
    out["spi_3"] = compute_spi(precip, SPI3_DAYS, CALIB_START, CALIB_END).reindex(hist.index)
    rz = root_zone_soil_moisture(hist)
    out["soil_moisture_percentile"] = soil_moisture_percentile(rz.rolling(SM_SMOOTH_DAYS, min_periods=7).mean(), CLIM_YEARS)
    out["sm_root_0_100"] = rz
    out.index.name = "date"
    return out


# =====================================================================================================
# drought status
# =====================================================================================================
def season_sowing_date(sowing: date, on: date) -> date:
    """Latest anniversary of ``sowing`` (same month/day) on or before ``on`` (29 Feb -> 28 Feb)."""
    on_d = _ts(on).date()
    for year in (on_d.year, on_d.year - 1):
        try:
            cand = sowing.replace(year=year)
        except ValueError:
            cand = date(year, 2, 28)
        if cand <= on_d:
            return cand
    return sowing.replace(year=on_d.year - 1)  # pragma: no cover - unreachable


@dataclass
class DroughtAssessment:
    """``DroughtStatus`` plus the caveats and diagnostics that do not fit the shared data model."""
    status: DroughtStatus
    limitations: list[str] = dc_field(default_factory=list)
    cdi_trace: list[tuple[str, str]] = dc_field(default_factory=list)   # (date, class) every 10 days
    details: dict[str, Any] = dc_field(default_factory=dict)


def _ndvi_active(t: pd.Timestamp, sowing: date, season_days: int, climate: str, crop: str) -> bool:
    """Heuristic crop mask: vegetation anomalies are evaluated from sowing + 30 d until harvest, and not in
    Dec-Feb for autumn-sown cereals in cold-winter climates (dormancy)."""
    k = (t - _ts(sowing)).days
    if k < NDVI_SEASON_START_DAYS or k > season_days:
        return False
    if climate == "temperate" and crop in ("winter_wheat", "winter_barley") and t.month in (12, 1, 2):
        return False
    return True


def assess_drought(field_parcel: FieldParcel, on: date, daily_hist: pd.DataFrame,
                   forecast_daily: pd.DataFrame | None = None, ndvi: pd.Series | pd.DataFrame | None = None,
                   m1_cdi_class: str | int | None = None, *,
                   irrigation_mm: pd.Series | None = None) -> DroughtAssessment:
    """Full drought assessment for one field and day (see :func:`drought_status`).

    Uses only observations up to ``on`` for indicator values (replay-safe); distribution parameters and
    percentiles use the fixed 1991-2020 reference period of ``daily_hist`` (WMO normal), which for replays
    of earlier years includes later data (standard for retrospective analysis). ``irrigation_mm`` (mm per
    day, logged or assumed by the engine for irrigated plots) enters the root-zone water balance only; the
    CDI class describes the rain-fed (meteorological / agricultural) drought of the grid cell.
    """
    on_ts = _ts(on)
    hist = _daily_frame(daily_hist)
    if "precip" not in hist.columns:
        raise ValueError("daily_hist needs a 'precip' column")
    lim: list[str] = [LIM_REANALYSIS, LIM_CDI_ADAPTED]
    details: dict[str, Any] = {}

    # --- climatology coverage ---
    precip = pd.to_numeric(hist["precip"], errors="coerce")
    calib = precip.loc[(precip.index >= pd.Timestamp(CALIB_START)) & (precip.index <= pd.Timestamp(CALIB_END))]
    calib_years = int((calib.groupby(calib.index.year).count() >= 330).sum()) if not calib.empty else 0
    details["calibration_years"] = calib_years
    if calib_years < 30:
        lim.append(LIM_SHORT_CLIM)

    # --- SPI ---
    spi1_s = compute_spi(precip, SPI1_DAYS, CALIB_START, CALIB_END) if precip.notna().any() else None
    spi3_s = compute_spi(precip, SPI3_DAYS, CALIB_START, CALIB_END) if precip.notna().any() else None
    spi1, d1 = _latest(spi1_s, on_ts, MAX_DATA_LAG_DAYS)
    spi3, d3 = _latest(spi3_s, on_ts, MAX_DATA_LAG_DAYS)
    if spi1 is None and spi3 is None:
        lim.append(LIM_SPI_NA)

    # --- soil moisture (dekadal mean of the 0-100 cm root zone) ---
    rz = root_zone_soil_moisture(hist)
    pct_s = None
    if rz.notna().any():
        rz10 = rz.rolling(SM_SMOOTH_DAYS, min_periods=7).mean()
        pct_s = soil_moisture_percentile(rz10, CLIM_YEARS)
    sm_pct, dsm = _latest(pct_s, on_ts, MAX_DATA_LAG_DAYS)
    if sm_pct is None:
        lim.append(LIM_SM_NA)
    data_dates = [d for d in (d1, d3, dsm) if d is not None]
    if data_dates and min(data_dates) < on_ts - pd.Timedelta(days=1):
        lim.append(LIM_DATA_LAG)
    details["data_dates"] = {"spi_1": str(d1.date()) if d1 is not None else None,
                             "spi_3": str(d3.date()) if d3 is not None else None,
                             "soil_moisture": str(dsm.date()) if dsm is not None else None}

    # --- crop calendar ---
    sowing = season_sowing_date(field_parcel.sowing_date, on_ts.date())
    climate = detect_climate(hist)
    season_days = crop_parameters(field_parcel.crop, climate).season_days
    details.update({"season_sowing": str(sowing), "climate": climate, "season_days": season_days})

    # --- vegetation (NDVI anomaly) ---
    ndvi_z_s: pd.Series | None = None
    if ndvi is not None:
        try:
            ndvi_z_s = ndvi_anomaly_z(ndvi).dropna()
            ndvi_years = _ndvi_series(ndvi).index.year.nunique()
            details["ndvi_years"] = int(ndvi_years)
            if ndvi_years < 10:
                lim.append(LIM_NDVI_SHORT)
        except (TypeError, ValueError):
            ndvi_z_s = None

    def ndvi_at(t: pd.Timestamp) -> float | None:
        if ndvi_z_s is None or not _ndvi_active(t, season_sowing_date(field_parcel.sowing_date, t.date()),
                                                 season_days, climate, field_parcel.crop):
            return None
        return _latest(ndvi_z_s, t, NDVI_MAX_AGE_DAYS)[0]

    ndvi_z = ndvi_at(on_ts)
    if ndvi is None or ndvi_z_s is None or ndvi_z_s.empty:
        lim.append(LIM_NDVI_NA)
    elif not _ndvi_active(on_ts, sowing, season_days, climate, field_parcel.crop):
        lim.append(LIM_NDVI_SEASON)
    elif ndvi_z is None:
        lim.append(LIM_NDVI_NA)
    elif spi1 is not None and spi1 > 1.0 and ndvi_z < 0.0:
        lim.append(LIM_NDVI_WET)

    # --- CDI with 10-day persistence chain ---
    trace: list[tuple[str, str]] = []
    prev = "normal"
    for k in range(CDI_SPINUP_STEPS, -1, -1):
        t = on_ts - pd.Timedelta(days=CDI_STEP_DAYS * k)
        s1_t = _latest(spi1_s, t, MAX_DATA_LAG_DAYS)[0]
        s3_t = _latest(spi3_s, t, MAX_DATA_LAG_DAYS)[0]
        sm_t = _latest(pct_s, t, MAX_DATA_LAG_DAYS)[0]
        prev = classify_cdi(s3_t, s1_t, sm_t, ndvi_at(t), prev)
        trace.append((str(t.date()), prev))
    cdi_class = trace[-1][1]
    source = "agroduet-indicators"
    if m1_cdi_class is not None:
        details["agroduet_cdi_class"] = cdi_class
        cdi_class = drought_class_from_m1(m1_cdi_class)
        source = "nostradamus-m1"
        lim.append(LIM_M1_USED)

    # --- root-zone water balance ---
    deficit = None
    if field_parcel.soil_field_capacity_mm and "et0" in hist.columns:
        wb = water_balance(hist, field_parcel.soil_field_capacity_mm, field_parcel.crop, sowing, end=on_ts.date(),
                           climate=climate, irrigation_mm=irrigation_mm)
        valid = wb.loc[~wb["data_gap"]]
        if not valid.empty:
            deficit = float(valid["depletion_mm"].iloc[-1])
            details["water_balance"] = {"date": str(valid.index[-1].date()), "raw_mm": float(valid["raw_mm"].iloc[-1]),
                                        "taw_mm": float(valid["taw_mm"].iloc[-1]), "ks": float(valid["ks"].iloc[-1]),
                                        "stage": str(valid["stage"].iloc[-1]),
                                        "irrigation_mm_season": round(float(wb["irrigation_mm"].sum()), 1)}
        lim.append(LIM_WB_INIT)
    else:
        lim.append(LIM_NO_CAPACITY if not field_parcel.soil_field_capacity_mm else LIM_NO_ET0)

    # --- outlook ---
    outlook = "stable"
    fc_info = None
    if forecast_daily is not None:
        res = forecast_outlook(hist, forecast_daily, on_ts.date())
        if res is not None:
            outlook, fc_info = res
            if fc_info.get("method") != "standardised":
                lim.append(LIM_FC_NOCLIM)
    if fc_info is None:
        lim.append(LIM_NO_FC)
    details["outlook"] = fc_info

    # --- drivers (weights 0: the CDI is a class, not an additive score) ---
    drivers: list[Driver] = []
    def add(key: str, value: float | None, unit: str, nd: int) -> None:
        if value is not None and math.isfinite(value):
            drivers.append(Driver(key=key, value=round(float(value), nd), unit=unit, weight=0.0, source="agroduet-indicators"))
    add("driver.spi_3", spi3, "", 2)
    add("driver.spi_1", spi1, "", 2)
    add("driver.soil_moisture_percentile", sm_pct, "%", 1)
    add("driver.ndvi_anomaly", ndvi_z, "z", 2)
    add("driver.water_deficit", deficit, "mm", 1)
    add("driver.forecast_balance", fc_info["balance_mm"] if fc_info else None, "mm", 1)

    status = DroughtStatus(
        date=on_ts.date(),
        cdi_class=cdi_class,
        spi_1=round(spi1, 2) if spi1 is not None else None,
        spi_3=round(spi3, 2) if spi3 is not None else None,
        soil_moisture_percentile=round(sm_pct, 1) if sm_pct is not None else None,
        ndvi_anomaly_z=round(ndvi_z, 2) if ndvi_z is not None else None,
        water_deficit_mm=round(deficit, 1) if deficit is not None else None,
        outlook_7d=outlook,
        drivers=drivers,
        source=source,
    )
    # de-duplicate limitation keys, keep order
    seen: set[str] = set()
    lim = [x for x in lim if not (x in seen or seen.add(x))]
    return DroughtAssessment(status=status, limitations=lim, cdi_trace=trace, details=details)


def drought_status(field: FieldParcel, on: date, daily_hist: pd.DataFrame, forecast_daily: pd.DataFrame | None = None,
                   ndvi: pd.Series | None = None, m1_cdi_class: str | None = None) -> DroughtStatus:
    """Field-level drought status on ``on`` (contract function).

    ``daily_hist``: daily weather (contract columns; >= 30 years incl. 1991-2020 for full quality, up to at
    least ``on``). ``forecast_daily``: optional daily forecast (``precip``, ``et0``) for the 7-day outlook.
    ``ndvi``: optional NDVI observations (Series, or B3's ``ndvi_timeseries`` frame). ``m1_cdi_class``:
    NOSTRADAMUS M1 CDI class - if given it is used as ``cdi_class`` (source ``nostradamus-m1``) while the
    AgroDuet indicators remain as explanatory drivers. Indicators that cannot be computed are None.
    Use :func:`assess_drought` to also obtain the limitation keys and the CDI trace.
    """
    return assess_drought(field, on, daily_hist, forecast_daily, ndvi, m1_cdi_class).status
