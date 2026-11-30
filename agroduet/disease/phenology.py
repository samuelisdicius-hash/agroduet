# SPDX-License-Identifier: Apache-2.0
"""Thermal-time growth-stage model (Zadoks codes) for winter wheat and winter barley.

Model structure (lab prototype, TRL 4). Every number is either taken from a cited source or
calibrated on public observations by :mod:`agroduet.disease.phenology_calibration`:

1. **Sowing -> emergence (GS10)**: 150 degC-days of thermal time above 0 degC (AHDB benchmark
   "sowing to emergence 150 degC days", AHDB Wheat / Barley Growth Guides,
   https://ahdb.org.uk/knowledge-library/establishment-in-wheat-germination-and-emergence-gs0-gs2).
2. **Leaves 1-3 (GS10-12)**: AHDB phyllochron benchmarks (degC-days above 0 degC per leaf):
   122 winter wheat, 108 winter barley, 82 spring barley. Tillering (GS21-29) is *assumed* to start
   at the 3-leaf stage and is interpolated linearly on the development clock up to GS31.
3. **Emergence -> GS31 and GS51**: photo-vernal-thermal time (PVTT) as in Eyshi Rezaei, Siebert,
   Hueging & Ewert (2018) "Climate change effect on wheat phenology depends on cultivar change", Scientific
   Reports 8:4891, doi:10.1038/s41598-018-23101-2 (SIMPLACE<LINTUL2> phenology): daily
   PVTT = Teff x Pf x Vf, Teff = Tmean - 1 degC (linear decline between 32 and 40 degC), photoperiod
   factor Pf linear between 7 h (0) and 17 h (1), vernalisation factor Vf linear in accumulated
   vernalisation days between 0 and 30 (daily rate 1 between 4 and 10 degC, linear to 0 at -4 and
   17 degC). The PVTT *thresholds* for GS31 and GS51 are **calibrated** (medians) on Deutscher
   Wetterdienst (DWD) phenological observations at the stations within 50 km of the DLG
   Bernburg-Strenzfeld site, harvest years 2005-2023 except 2018; harvest years 2018, 2024 and 2025
   are held out for validation (``phenology_calibration.py``,
   ``tests/fixtures/disease_dwd_phenology_bernburg.csv``). Photoperiod uses the WOFOST/LINTUL
   photoperiodic day length (sun elevation -4 degrees); that SIMPLACE uses the same convention is an
   assumption - the calibration absorbs any difference.
4. **GS51 -> GS61 (flowering)**: 60 degC-days PVTT (Rezaei et al. 2018 assume "a difference in the
   PVTT of 60 degC day ... from heading to flowering").
5. **GS61 -> GS71**: 9 calendar days (AHDB wheat growth guide: canopies senesce rapidly "from GS71,
   about nine days after flowering").
6. **GS75 (milk) and GS87 (end of grain fill)**: thermal time above 0 degC since GS51, calibrated on
   the same DWD observations (phase 19 "Milchreife", BBCH 75 - wheat only - and phase 21
   "Gelbreife", BBCH 87). Barley GS71-87 is interpolated (no DWD milk-ripeness phase for barley).
7. **GS87 -> GS92 (ripe)**: AHDB ripening benchmarks in calendar days (wheat: grain moisture "45 to
   20% ... in two weeks" = 14 d; barley: "Ripening period = 20 days").

Between anchors the Zadoks code is interpolated linearly on the respective clock (assumption).
``method="gdd"`` replaces step 3-4 by plain thermal time above 0 degC since sowing (thresholds
calibrated the same way; heading -> flowering = 70 degC-days, an approximate conversion of the
60 degC-days PVTT) and is kept only as a transparent baseline for comparison.

Limitations: one parameter set per crop (no cultivar input); air temperature of one reanalysis grid
cell; the DWD observations come from farm fields within 50 km, not from the DLG plots; calibrated
for central Germany and only *applied* elsewhere (e.g. Cyprus, where spring-type barley cultivars
are common); spring barley re-uses winter-barley thresholds (placeholder, not calibrated). To be
re-calibrated with DLG / ECoE plot observations in Sprint 3.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from typing import Literal

import numpy as np
import pandas as pd

from .. import config
from ..models import FieldParcel, GrowthStage

Method = Literal["pvtt", "gdd"]

# --- Literature constants --------------------------------------------------------------------------
GDD_BASE_C = 0.0                  # AHDB: thermal time above 0 degC
EMERGENCE_GDD = 150.0             # AHDB benchmark sowing -> 50 % emergence (wheat and barley)
PHYLLOCHRON_GDD = {"winter_wheat": 122.0, "winter_barley": 108.0, "spring_barley": 82.0}  # AHDB
LEAVES_BEFORE_TILLERING = 3       # assumption: tillering (GS21) from the 3-leaf stage
PVTT_TBASE_C = 1.0                # Rezaei et al. 2018
PVTT_TLIM_C = 32.0                # Rezaei et al. 2018
PVTT_TUPP_C = 40.0                # Rezaei et al. 2018
PHOTOPERIOD_BASE_H = 7.0          # Rezaei et al. 2018
PHOTOPERIOD_SAT_H = 17.0          # Rezaei et al. 2018
PHOTOPERIOD_SUN_ANGLE_DEG = -4.0  # WOFOST/LINTUL photoperiodic day length convention (assumption)
VERNALISATION_DAYS_SAT = 30.0     # Rezaei et al. 2018
VERNALISATION_T = (-4.0, 4.0, 10.0, 17.0)  # Rezaei et al. 2018: rate 0 -> 1 -> 1 -> 0
HEADING_TO_FLOWERING_PVTT = 60.0  # Rezaei et al. 2018
HEADING_TO_FLOWERING_GDD = 70.0   # "gdd" baseline only: approx. conversion of the 60 degC-d PVTT
FLOWERING_TO_GS71_DAYS = 9        # AHDB wheat growth guide
RIPENING_DAYS = {"winter_wheat": 14, "winter_barley": 20, "spring_barley": 20}  # AHDB benchmarks


@dataclass(frozen=True)
class PhenologyParams:
    """Stage thresholds for one crop and method (provenance: module docstring)."""

    gs31: float                 # PVTT since emergence ("pvtt") or GDD since sowing ("gdd")
    gs51: float                 # same clock as gs31
    gdd51_gs75: float | None    # thermal time > 0 degC from GS51 to GS75 (None: interpolate)
    gdd51_gs87: float           # thermal time > 0 degC from GS51 to GS87


# DWD-calibrated thresholds (medians over station-seasons, rounded to 5 degC-days) produced by
# ``python -m agroduet.disease.phenology_calibration``; tests/test_phenology.py re-runs the
# calibration on the committed fixture and checks that it reproduces these numbers.
# Calibration run 2026-11-30: winter wheat n = 235 station-seasons, winter barley n = 183.
# Held-out validation (2018, 2024, 2025) and LOYO errors: table in the phenology_calibration module
# docstring; the PVTT clock clearly beats the plain-GDD baseline (e.g. 2024 wheat GS31 bias -7 d vs
# -31 d), which is why "pvtt" is the default.
CALIBRATED: dict[str, dict[str, PhenologyParams]] = {
    "winter_wheat": {
        "pvtt": PhenologyParams(gs31=300.0, gs51=685.0, gdd51_gs75=530.0, gdd51_gs87=825.0),
        "gdd": PhenologyParams(gs31=1180.0, gs51=1635.0, gdd51_gs75=530.0, gdd51_gs87=825.0),
    },
    "winter_barley": {
        "pvtt": PhenologyParams(gs31=270.0, gs51=505.0, gdd51_gs75=None, gdd51_gs87=715.0),
        "gdd": PhenologyParams(gs31=1210.0, gs51=1520.0, gdd51_gs75=None, gdd51_gs87=715.0),
    },
}
CROP_ALIASES = {"spring_barley": "winter_barley"}   # placeholder, see limitations

STAGE_LABELS: list[tuple[int, int, str]] = [
    (0, 19, "gs.emergence"),
    (20, 29, "gs.tillering"),
    (30, 39, "gs.stem_elongation"),
    (40, 49, "gs.booting"),
    (50, 59, "gs.heading"),
    (60, 69, "gs.flowering"),
    (70, 89, "gs.grain_fill"),
    (90, 99, "gs.ripening"),
]
_TILLER_CODES = list(range(21, 30))
_STEM_CODES = [31, 32, 33, 34, 35, 36, 37, 39, 41, 43, 45, 47, 49]
_HEADING_CODES = [51, 53, 55, 57, 59]
_FLOWER_CODES = [61, 63, 65, 67, 69]
_CODES_71_75 = [71, 73, 75]
_CODES_75_87 = [75, 77, 83, 85, 87]
_CODES_71_87 = [71, 73, 75, 77, 83, 85, 87]
KEY_STAGES = (10, 21, 31, 39, 51, 61, 65, 69, 71, 75, 87, 92)


def label_key(zadoks: int) -> str:
    """i18n label key (``gs.*``) for a Zadoks code."""
    for lo, hi, key in STAGE_LABELS:
        if lo <= zadoks <= hi:
            return key
    return "gs.ripening"


def season_sowing_date(field: FieldParcel, on: date) -> date:
    """Sowing date of the season containing ``on``: the latest date with the field's sowing
    month/day that is on or before ``on`` (29 Feb falls back to 28 Feb in non-leap years)."""
    month, day = field.sowing_date.month, field.sowing_date.day

    def _mk(year: int) -> date:
        try:
            return date(year, month, day)
        except ValueError:
            return date(year, month, 28)

    candidate = _mk(on.year)
    return candidate if candidate <= on else _mk(on.year - 1)


def photoperiod_hours(lat: float, day_of_year: np.ndarray | int,
                      sun_angle_deg: float = PHOTOPERIOD_SUN_ANGLE_DEG) -> np.ndarray:
    """Photoperiodic day length (h) following WOFOST's ASTRO routine (sun elevation ``sun_angle_deg``)."""
    doy = np.asarray(day_of_year, dtype=float)
    rad = math.pi / 180.0
    dec = -np.arcsin(math.sin(23.45 * rad) * np.cos(2.0 * math.pi * (doy + 10.0) / 365.0))
    sinld = math.sin(lat * rad) * np.sin(dec)
    cosld = math.cos(lat * rad) * np.cos(dec)
    ratio = np.clip((-math.sin(sun_angle_deg * rad) + sinld) / cosld, -1.0, 1.0)
    return 12.0 * (1.0 + 2.0 * np.arcsin(ratio) / math.pi)


def photoperiod_factor(hours: np.ndarray) -> np.ndarray:
    """Rezaei et al. (2018): 0 below 7 h, 1 above 17 h, linear in between."""
    span = PHOTOPERIOD_SAT_H - PHOTOPERIOD_BASE_H
    return np.clip((np.asarray(hours, dtype=float) - PHOTOPERIOD_BASE_H) / span, 0.0, 1.0)


def vernalisation_rate(tmean: np.ndarray) -> np.ndarray:
    """Daily vernalisation increment (days): trapezoid -4/4/10/17 degC (Rezaei et al. 2018)."""
    t = np.asarray(tmean, dtype=float)
    a, b, c, d = VERNALISATION_T
    rate = np.where((t >= b) & (t <= c), 1.0, 0.0)
    rate = np.where((t > a) & (t < b), (t - a) / (b - a), rate)
    rate = np.where((t > c) & (t < d), (d - t) / (d - c), rate)
    return np.where(np.isnan(t), 0.0, rate)


def effective_temperature(tmean: np.ndarray) -> np.ndarray:
    """Teff above 1 degC with a linear decline between 32 and 40 degC (Rezaei et al. 2018)."""
    t = np.asarray(tmean, dtype=float)
    teff = np.where((t >= PVTT_TBASE_C) & (t <= PVTT_TLIM_C), t - PVTT_TBASE_C, 0.0)
    hot = (t > PVTT_TLIM_C) & (t <= PVTT_TUPP_C)
    decline = (PVTT_TUPP_C - t) * (PVTT_TLIM_C - PVTT_TBASE_C) / (PVTT_TUPP_C - PVTT_TLIM_C)
    teff = np.where(hot, decline, teff)
    return np.where(np.isnan(t), 0.0, teff)


def daily_mean_temperature(daily: pd.DataFrame, start: date, end: date | None = None,
                           max_gap_days: int = 3) -> pd.Series:
    """Daily mean temperature from ``start`` to ``end`` (column ``tmean``, else (tmin+tmax)/2).

    Gaps of up to ``max_gap_days`` are interpolated linearly. Raises ``ValueError`` if the data
    start after ``start`` or contain longer gaps.
    """
    if daily is None or len(daily) == 0:
        raise ValueError("daily weather is empty")
    df = daily.copy()
    df.index = pd.DatetimeIndex(pd.to_datetime(df.index)).normalize()
    df = df[~df.index.duplicated(keep="last")].sort_index()
    has_minmax = {"tmin", "tmax"} <= set(df.columns)
    if "tmean" in df.columns:
        t = df["tmean"].astype(float)
        if has_minmax:
            t = t.fillna((df["tmin"].astype(float) + df["tmax"].astype(float)) / 2.0)
    elif has_minmax:
        t = (df["tmin"].astype(float) + df["tmax"].astype(float)) / 2.0
    else:
        raise ValueError("daily weather needs column 'tmean' or 'tmin' + 'tmax'")
    t = t.dropna()
    if t.empty:
        raise ValueError("daily weather has no valid temperature")
    start_ts = pd.Timestamp(start)
    if t.index.min() > start_ts:
        raise ValueError(f"daily weather starts {t.index.min().date()}, after {start}")
    stop_ts = t.index.max() if end is None else min(pd.Timestamp(end), t.index.max())
    if stop_ts < start_ts:
        raise ValueError(f"daily weather ends {t.index.max().date()}, before {start}")
    t = t.reindex(pd.date_range(start_ts, stop_ts, freq="D"))
    if t.isna().any():
        t = t.interpolate(limit=max_gap_days, limit_area="inside")
        if t.isna().any():
            raise ValueError(f"daily temperature has gaps longer than {max_gap_days} days")
    t.index.name = "date"
    return t


def resolve_lat(daily: pd.DataFrame | None, lat: float | None) -> float:
    """Latitude for the photoperiod: explicit ``lat`` > ``daily.attrs['lat']`` > DLG Bernburg."""
    if lat is not None:
        return float(lat)
    attrs = getattr(daily, "attrs", None) or {}
    if attrs.get("lat") is not None:
        return float(attrs["lat"])
    return config.SITES["dlg-bernburg"].lat


def development_clocks(sowing: date, daily: pd.DataFrame, end: date | None = None,
                       lat: float | None = None) -> pd.DataFrame:
    """Threshold-independent clocks from sowing: ``tmean``, ``gdd`` (> 0 degC since sowing),
    ``emerged`` (bool, gdd >= 150) and ``pvtt`` (photo-vernal-thermal time since emergence)."""
    tmean = daily_mean_temperature(daily, sowing, end)
    t = tmean.to_numpy()
    gdd = np.cumsum(np.maximum(t - GDD_BASE_C, 0.0))
    emerged = gdd >= EMERGENCE_GDD
    after = np.zeros(len(t), dtype=bool)
    if emerged.any():
        after[int(np.argmax(emerged)) + 1:] = True        # accumulate from the day after emergence
    vern = np.cumsum(np.where(after, vernalisation_rate(t), 0.0))
    vf = np.minimum(vern / VERNALISATION_DAYS_SAT, 1.0)
    pf = photoperiod_factor(photoperiod_hours(resolve_lat(daily, lat), tmean.index.day_of_year.to_numpy()))
    pvtt = np.cumsum(np.where(after, effective_temperature(t) * pf * vf, 0.0))
    return pd.DataFrame({"tmean": t, "gdd": gdd, "emerged": emerged, "pvtt": pvtt}, index=tmean.index)


def get_params(crop: str, method: Method = "pvtt") -> PhenologyParams:
    """Calibrated thresholds for ``crop`` (spring barley -> winter barley placeholder)."""
    key = CROP_ALIASES.get(crop, crop)
    if key not in CALIBRATED:
        raise ValueError(f"no phenology parameters for crop {crop!r}")
    return CALIBRATED[key][method]


def _pick(codes: list[int], frac: float) -> int:
    frac = min(max(frac, 0.0), 0.999999)
    return codes[int(frac * len(codes))]


def simulate(crop: str, sowing: date, daily: pd.DataFrame, end: date | None = None, *,
             lat: float | None = None, method: Method = "pvtt",
             params: PhenologyParams | None = None) -> pd.DataFrame:
    """Run the stage model day by day from ``sowing`` to ``end`` (default: end of ``daily``).

    Returns the :func:`development_clocks` frame plus ``gdd51`` (thermal time > 0 degC since GS51)
    and ``zadoks`` (int, non-decreasing).
    """
    p = params or get_params(crop, method)
    phyllo = PHYLLOCHRON_GDD.get(crop, PHYLLOCHRON_GDD[CROP_ALIASES.get(crop, "winter_wheat")])
    ripening = RIPENING_DAYS.get(crop, 14)
    clk = development_clocks(sowing, daily, end, lat)
    gdd = clk["gdd"].to_numpy()
    pvtt = clk["pvtt"].to_numpy()
    emerged = clk["emerged"].to_numpy()
    gdd_inc = np.diff(np.concatenate([[0.0], gdd]))
    n = len(gdd)
    zadoks = np.zeros(n, dtype=int)
    gdd51 = np.zeros(n)
    em_i = gs31_i = gs51_i = gs61_i = gs71_i = gs75_i = gs87_i = None
    clock_tiller: float | None = None
    g51 = 0.0
    g51_at_71 = 0.0
    z_prev = 0
    for i in range(n):
        if em_i is None and emerged[i]:
            em_i = i
        clock = pvtt[i] if method == "pvtt" else gdd[i]
        if gs51_i is not None and i > gs51_i:
            g51 += gdd_inc[i]
        gdd51[i] = g51
        # ---- transitions (each requires the previous stage) ----
        if em_i is not None and gs31_i is None and clock >= p.gs31:
            gs31_i = i
        if gs31_i is not None and gs51_i is None and clock >= p.gs51:
            gs51_i = i
        if gs51_i is not None and gs61_i is None:
            if (pvtt[i] >= p.gs51 + HEADING_TO_FLOWERING_PVTT) if method == "pvtt" \
                    else (g51 >= HEADING_TO_FLOWERING_GDD):
                gs61_i = i
        if gs61_i is not None and gs71_i is None and i - gs61_i >= FLOWERING_TO_GS71_DAYS:
            gs71_i, g51_at_71 = i, g51
        if gs71_i is not None and gs75_i is None and p.gdd51_gs75 is not None and g51 >= p.gdd51_gs75:
            gs75_i = i
        if gs71_i is not None and gs87_i is None and g51 >= p.gdd51_gs87:
            gs87_i = i
        # ---- Zadoks code ----
        if em_i is None:
            z = int(9 * min(gdd[i] / EMERGENCE_GDD, 0.999))
        elif gs31_i is None:
            leaves = (gdd[i] - gdd[em_i]) / phyllo
            if leaves < LEAVES_BEFORE_TILLERING:
                z = 10 + int(leaves)
            else:
                if clock_tiller is None:
                    clock_tiller = clock
                z = _pick(_TILLER_CODES, (clock - clock_tiller) / max(p.gs31 - clock_tiller, 1e-6))
        elif gs51_i is None:
            z = _pick(_STEM_CODES, (clock - p.gs31) / max(p.gs51 - p.gs31, 1e-6))
        elif gs61_i is None:
            frac = ((pvtt[i] - p.gs51) / HEADING_TO_FLOWERING_PVTT) if method == "pvtt" \
                else (g51 / HEADING_TO_FLOWERING_GDD)
            z = _pick(_HEADING_CODES, frac)
        elif gs71_i is None:
            z = _pick(_FLOWER_CODES, (i - gs61_i) / FLOWERING_TO_GS71_DAYS)
        elif gs87_i is None:
            if p.gdd51_gs75 is None:
                z = _pick(_CODES_71_87, (g51 - g51_at_71) / max(p.gdd51_gs87 - g51_at_71, 1e-6))
            elif gs75_i is None:
                z = _pick(_CODES_71_75, (g51 - g51_at_71) / max(p.gdd51_gs75 - g51_at_71, 1e-6))
            else:
                start = max(p.gdd51_gs75, g51_at_71)
                z = _pick(_CODES_75_87, (g51 - start) / max(p.gdd51_gs87 - start, 1e-6))
        else:
            days = i - gs87_i
            z = 87 if days < ripening / 2 else (91 if days < ripening else 92)
        z = max(z, z_prev)
        zadoks[i] = z
        z_prev = z
    out = clk.copy()
    out["gdd51"] = gdd51
    out["zadoks"] = zadoks
    return out


def stage_dates(sim: pd.DataFrame, stages: tuple[int, ...] = KEY_STAGES) -> dict[int, date | None]:
    """First date on which the simulated Zadoks code reaches each code in ``stages``."""
    z = sim["zadoks"]
    result: dict[int, date | None] = {}
    for s in stages:
        hit = z[z >= s]
        result[s] = hit.index[0].date() if len(hit) else None
    return result


def growth_stage_series(crop: str, sowing: date, daily: pd.DataFrame, *, lat: float | None = None,
                        method: Method = "pvtt") -> pd.Series:
    """Zadoks code per day from ``sowing`` to the last day of ``daily`` (``pd.Series`` named
    ``zadoks``, index ``date``). See the module docstring for model provenance and limitations."""
    sim = simulate(crop, sowing, daily, lat=lat, method=method)
    s = sim["zadoks"].astype(int)
    s.name = "zadoks"
    return s


def growth_stage(crop: str, sowing: date, daily: pd.DataFrame, on: date, *,
                 lat: float | None = None, method: Method = "pvtt",
                 max_stale_days: int = 5) -> GrowthStage:
    """Growth stage on ``on`` for a crop sown on ``sowing``.

    ``daily`` must cover ``sowing`` .. ``on``; if it ends up to ``max_stale_days`` before ``on`` the
    last simulated stage is returned (development is *not* extrapolated), otherwise ``ValueError``.
    ``lat`` (photoperiod) defaults to ``daily.attrs['lat']`` or the DLG Bernburg site.
    """
    if on < sowing:
        raise ValueError(f"date {on} is before sowing {sowing}")
    sim = simulate(crop, sowing, daily, end=on, lat=lat, method=method)
    last = sim.index[-1].date()
    if (on - last).days > max_stale_days:
        raise ValueError(f"daily weather ends {last}, more than {max_stale_days} days before {on}")
    row = sim.iloc[-1]
    z = int(row["zadoks"])
    return GrowthStage(date=on, zadoks=z, label_key=label_key(z),
                       gdd_since_sowing=round(float(row["gdd"]), 1), source="agroduet-gdd")
