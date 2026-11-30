# SPDX-License-Identifier: Apache-2.0
"""Daily indicator time series of one field for charts (``GET /api/v1/fields/{id}/timeseries``).

Output (JSON-ready, ``None`` where a value cannot be computed)::

    {"dates": [...], "spi_3": [...], "soil_moisture_percentile": [...], "zadoks": [...],
     "disease": {"septoria_tritici": [...], ...}, "precip": [...], "unavailable": [...]}

The series use the same B1/B2 functions as the risk card (through the provider wrappers of
:mod:`agroduet.engine.fusion`): SPI-3 = 90-day gamma SPI calibrated on 1991-2020; soil-moisture
percentile = 0-100 cm root-zone soil moisture, 10-day running mean, vs. the 1991-2020 day-of-year
climatology (as in B1's ``drought_status``); ``zadoks`` = B2 thermal-time phenology per season;
disease = B2 rule scores (0..1). All series are causal (a value on day *d* uses data up to *d*).
Between harvest and the next sowing the stage is ``None`` (heuristic: harvest assumed
:data:`agroduet.engine.fusion.POST_RIPE_DAYS` = 14 days after Zadoks 92); the risk card applies the same
rule and reports "no crop" on those days (:func:`agroduet.engine.fusion.compute_growth_stage`).
"""
from __future__ import annotations

import importlib
import logging
import math
from datetime import date, timedelta
from typing import Any

import numpy as np
import pandas as pd

from .. import config
from ..models import FieldParcel
from . import fusion

log = logging.getLogger(__name__)

__all__ = ["MAX_RANGE_DAYS", "field_timeseries"]

MAX_RANGE_DAYS = 731
SPI3_DAYS = 90
SM_SMOOTH_DAYS_DEFAULT = 10
HOURLY_SPINUP_DAYS = 30
RIPE_ZADOKS = fusion.RIPE_ZADOKS        # Zadoks 92: grain hard, ripe for harvest
POST_RIPE_DAYS = fusion.POST_RIPE_DAYS  # heuristic: after this the stage is missing until the next sowing


def _to_list(series: pd.Series | None, index: pd.DatetimeIndex, ndigits: int = 3) -> list[Any]:
    if series is None:
        return [None] * len(index)
    s = pd.to_numeric(series, errors="coerce")
    s.index = fusion._naive_index(s.index).normalize()
    s = s[~s.index.duplicated(keep="last")].reindex(index)
    out: list[Any] = []
    for v in s.to_numpy(dtype=float):
        out.append(None if not math.isfinite(v) else round(float(v), ndigits))
    return out


def _zadoks_series(field: FieldParcel, daily: pd.DataFrame, start: date, end: date) -> pd.Series:
    """Zadoks code per day for all seasons overlapping ``[start, end]`` (NaN before sowing)."""
    sowing_fn = fusion._resolve("season_sowing_date", "agroduet.disease.phenology", "agroduet.disease")
    series_fn = fusion._resolve("growth_stage_series", "agroduet.disease.phenology", "agroduet.disease")
    days = pd.date_range(start, end, freq="D")
    probes = {start, end} | {d.date() for d in days if d.day == 1}
    seasons = sorted({sowing_fn(field, p) for p in probes})
    site = config.SITES.get(field.site_id)
    z = pd.Series(np.nan, index=days, dtype="float64")
    for sowing in seasons:
        if sowing > end:
            continue
        kwargs = {"lat": site.lat} if site is not None and fusion._accepts(series_fn, "lat") else {}
        s = series_fn(field.crop, sowing, daily, **kwargs)
        s.index = fusion._naive_index(s.index).normalize()
        s = s[(s.index >= pd.Timestamp(sowing)) & (s.index <= pd.Timestamp(end))].astype(float)
        harvest_end = fusion.assumed_harvest_end(s)   # same rule as the risk card (no crop afterwards)
        if harvest_end is not None:
            s = s[s.index <= harvest_end]
        common = s.index.intersection(days)
        z.loc[common] = s.loc[common].to_numpy()
    return z


def field_timeseries(field: FieldParcel, start: date, end: date, *, daily: pd.DataFrame | None = None,
                     hourly: pd.DataFrame | None = None, today_override: date | None = None) -> dict[str, Any]:
    """Indicator series of ``field`` for ``[start, end]`` (``end`` is clipped to today).

    Raises:
        ValueError: invalid range.
        fusion.DataUnavailableError: the daily weather history cannot be loaded.
    """
    now_day = today_override or fusion.today(field)
    end = min(end, now_day)
    if start > end:
        raise ValueError("start must not be after end (or after today)")
    if (end - start).days > MAX_RANGE_DAYS:
        raise ValueError(f"range longer than {MAX_RANGE_DAYS} days")
    lat, lon = fusion.weather_point(field)
    ref_end = min(fusion.reference_end(end), now_day)   # whole 1991-2020 reference period for SPI / percentiles
    if daily is None:
        try:
            daily = fusion.load_daily(lat, lon, fusion.CLIMATOLOGY_START, ref_end)
        except Exception as exc:  # noqa: BLE001
            raise fusion.DataUnavailableError(f"daily weather could not be loaded: {exc}") from exc
    d_ref = daily.copy()
    d_ref.index = fusion._naive_index(d_ref.index).normalize()
    d_ref = d_ref[d_ref.index <= pd.Timestamp(ref_end)]
    d = d_ref[d_ref.index <= pd.Timestamp(end)]
    if d.empty:
        raise fusion.DataUnavailableError(f"no daily weather up to {end}")
    dates = pd.date_range(start, end, freq="D")
    unavailable: list[str] = []

    spi3 = None
    try:
        spi_fn = fusion._resolve("spi", "agroduet.drought.spi", "agroduet.drought")
        spi3 = spi_fn(pd.to_numeric(d_ref["precip"], errors="coerce"), SPI3_DAYS)
    except Exception as exc:  # noqa: BLE001
        log.warning("SPI-3 series unavailable: %s", exc)
        unavailable.append("spi_3")

    sm_pct = None
    try:
        rz_fn = fusion._resolve("root_zone_soil_moisture", "agroduet.drought.indicators", "agroduet.drought")
        pct_fn = fusion._resolve("soil_moisture_percentile", "agroduet.drought.indicators", "agroduet.drought")
        try:
            smooth_days = int(getattr(importlib.import_module("agroduet.drought.indicators"), "SM_SMOOTH_DAYS",
                                      SM_SMOOTH_DAYS_DEFAULT))
        except ImportError:
            smooth_days = SM_SMOOTH_DAYS_DEFAULT
        rz = rz_fn(d_ref)
        sm_pct = pct_fn(rz.rolling(smooth_days, min_periods=max(1, smooth_days - 3)).mean())
    except Exception as exc:  # noqa: BLE001
        log.warning("soil-moisture percentile series unavailable: %s", exc)
        unavailable.append("soil_moisture_percentile")

    z_full = None
    spin_start = start - timedelta(days=HOURLY_SPINUP_DAYS)
    try:
        z_full = _zadoks_series(field, d, spin_start, end)
    except Exception as exc:  # noqa: BLE001
        log.warning("zadoks series unavailable: %s", exc)
        unavailable.append("zadoks")

    disease: dict[str, list[Any]] = {}
    try:
        table = fusion._resolve("DISEASES_BY_CROP", "agroduet.disease.rules", "agroduet.disease")
        crop_diseases = list(table.get(field.crop, []))
    except fusion.DependencyUnavailableError:
        crop_diseases = []
    if crop_diseases:
        try:
            if hourly is None:
                hourly = fusion.load_hourly(lat, lon, spin_start, end)
            series_fn = fusion._resolve("daily_risk_series", "agroduet.disease.rules", "agroduet.disease")
            if z_full is None:
                raise fusion.DataUnavailableError("no growth-stage series")
            frames = series_fn(field.crop, hourly, d, z_full.dropna().astype(int))
            for name in crop_diseases:
                frame = frames.get(name)
                disease[name] = _to_list(frame["score"] if frame is not None else None, dates)
        except Exception as exc:  # noqa: BLE001
            log.warning("disease series unavailable: %s", exc)
            unavailable.append("disease")
            disease = {name: [None] * len(dates) for name in crop_diseases}

    zadoks = _to_list(z_full, dates, 0)
    return {
        "field_id": field.id,
        "dates": [x.date().isoformat() for x in dates],
        "spi_3": _to_list(spi3, dates, 2),
        "soil_moisture_percentile": _to_list(sm_pct, dates, 1),
        "zadoks": [None if v is None else int(v) for v in zadoks],
        "disease": disease,
        "precip": _to_list(d["precip"] if "precip" in d.columns else None, dates, 1),
        "unavailable": unavailable,
    }
