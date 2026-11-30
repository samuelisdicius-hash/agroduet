# SPDX-License-Identifier: Apache-2.0
"""Weather data for AgroDuet: Open-Meteo archive (ERA5 / ERA5-Land reanalysis) and forecast API.

Contract (docs/CONTRACT.md, section 0):

* daily  DataFrame - index ``date`` (tz-naive local calendar days), columns
  ``tmin, tmax, tmean`` (degC), ``precip`` (mm), ``rh_mean`` (%), ``et0`` (mm, FAO-56 Penman-Monteith
  as computed by Open-Meteo), ``sm_0_7, sm_7_28, sm_28_100`` (m3/m3, daily means of the hourly
  ERA5-Land layers), ``leaf_wet_hours`` (h, derived), ``wind_mean`` (m/s, 10 m).
* hourly DataFrame - index ``time`` (tz-naive local time), columns ``temp, rh, precip, dewpoint,
  wind, leaf_wet, sm_0_7``.

Design decisions (all documented, none hidden):

* **Reanalysis model.** The archive is requested with ``models=era5_seamless`` (ERA5-Land 0.1 deg where
  the variable exists, ERA5 0.25 deg otherwise - Open-Meteo's ERA5-Land product carries no
  precipitation / ET0, verified 2026-11-30). This keeps 1991-today homogeneous; Open-Meteo's default
  ``best_match`` splices ECMWF IFS (2017+) into the series, which would bias SPI / percentile
  climatologies. Override with ``AGRODUET_OPEN_METEO_MODEL``.
* **Local time without DST.** Open-Meteo applies the *current* UTC offset of a named time zone to the
  whole requested period (verified: Europe/Berlin returned +1 h for July dates when queried in
  November), which would make cached data depend on the request date. We therefore request fixed-offset
  zones (``Etc/GMT-1`` = UTC+1 for Germany, ``Etc/GMT-2`` = UTC+2 for Cyprus): "local" means local
  *standard* time, every day has exactly 24 hours and the index is unique.
* **Leaf wetness** is a contract-defined heuristic proxy: an hour counts as wet if RH >= 90 % or
  precipitation >= 0.1 mm. It is not a measured leaf-wetness duration.
* **Cache.** One request per (lat, lon, year) returns daily and hourly blocks; both are stored as
  gzip CSV under ``config.CACHE_DIR/open-meteo``. Years are refetched only while they may still change
  (current year; ERA5T preliminary data younger than ~90 days). ``config.OFFLINE`` (env
  ``AGRODUET_OFFLINE=1``) disables all network access; the cache and then the test fixtures in
  ``tests/fixtures/weather_*`` (located via ``weather_fixtures_meta.json``) are used instead.
* **Archive latency.** ERA5 lags ~5-6 days. ``get_daily`` / ``get_hourly`` fill the trailing gap of
  meteorological variables (not soil moisture) from the Open-Meteo forecast API (``past_days``) and
  list the filled dates in ``df.attrs["filled_from_forecast"]``. Soil moisture is never filled from a
  forecast model because its climatology differs from ERA5-Land.

In the NOSTRADAMUS programme these series are replaced by IoT Observatory in-situ data and Data Cube
layers with the same DataFrame contract.

Data licence: Open-Meteo API data are provided under CC BY 4.0; they contain modified Copernicus
Climate Change Service information (ERA5 / ERA5-Land, ECMWF).
"""
from __future__ import annotations

import argparse
import gzip
import json
import logging
import math
import os
import time
from collections import deque
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Literal
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests

from .. import config
from ..models import DataSourceRef

log = logging.getLogger(__name__)

__all__ = [
    "DAILY_COLUMNS",
    "HOURLY_COLUMNS",
    "OpenMeteoError",
    "OfflineError",
    "RateLimitError",
    "get_daily",
    "get_hourly",
    "get_forecast_daily",
    "get_forecast_hourly",
    "weather_source_ref",
    "leaf_wet_flag",
    "daily_from_hourly",
    "utc_offset_hours",
]

# --- configuration (env overridable; endpoints come from agroduet.config) ----------------------------
ARCHIVE_MODEL = os.getenv("AGRODUET_OPEN_METEO_MODEL", "era5_seamless")
FORECAST_MODEL = os.getenv("AGRODUET_OPEN_METEO_FORECAST_MODEL", "best_match")
HTTP_TIMEOUT_S = float(os.getenv("AGRODUET_HTTP_TIMEOUT_S", "90"))
# Open-Meteo free tier: < 600 calls/min, 5 000/h, 10 000/day; a request with > 10 variables or > 14 days
# counts as several (fractional) calls. We stay well below the per-minute limit.
CALLS_PER_MINUTE = float(os.getenv("AGRODUET_OPEN_METEO_CALLS_PER_MIN", "400"))
FORECAST_TTL_H = float(os.getenv("AGRODUET_FORECAST_TTL_H", "3"))
RECENT_YEAR_TTL_H = float(os.getenv("AGRODUET_RECENT_YEAR_TTL_H", "12"))
ERA5_FINAL_AFTER_DAYS = 90       # ERA5T (preliminary) is replaced by final ERA5 within ~2-3 months
FORECAST_PAST_DAYS = 14
FORECAST_DAYS = 16
USER_AGENT = "AgroDuet-lab-prototype/0.1 (python-requests)"

LEAF_WET_RH_PCT = 90.0      # contract-defined heuristic (docs/CONTRACT.md)
LEAF_WET_PRECIP_MM = 0.1    # contract-defined heuristic (docs/CONTRACT.md)
MIN_HOURS_SM_MEAN = 12      # daily soil-moisture mean needs >= 12 valid hours
FIXTURE_MATCH_DEG = 0.05    # fixtures are used for requests within this distance of their coordinates

DAILY_COLUMNS: list[str] = [
    "tmin", "tmax", "tmean", "precip", "rh_mean", "et0",
    "sm_0_7", "sm_7_28", "sm_28_100", "leaf_wet_hours", "wind_mean",
]
HOURLY_COLUMNS: list[str] = ["temp", "rh", "precip", "dewpoint", "wind", "leaf_wet", "sm_0_7"]
_SM_COLUMNS = ["sm_0_7", "sm_7_28", "sm_28_100"]
_DAILY_MET_COLUMNS = ["tmin", "tmax", "tmean", "precip", "rh_mean", "et0", "wind_mean", "leaf_wet_hours"]
_HOURLY_MET_COLUMNS = ["temp", "rh", "precip", "dewpoint", "wind", "leaf_wet"]

# Open-Meteo variable name -> contract column (names verified against the live API, 2026-11-30)
_DAILY_API: dict[str, str] = {
    "temperature_2m_max": "tmax",
    "temperature_2m_min": "tmin",
    "temperature_2m_mean": "tmean",
    "precipitation_sum": "precip",
    "relative_humidity_2m_mean": "rh_mean",
    "et0_fao_evapotranspiration": "et0",
    "wind_speed_10m_mean": "wind_mean",
}
_HOURLY_API: dict[str, str] = {
    "temperature_2m": "temp",
    "relative_humidity_2m": "rh",
    "dew_point_2m": "dewpoint",
    "precipitation": "precip",
    "wind_speed_10m": "wind",
    "soil_moisture_0_to_7cm": "sm_0_7",
    "soil_moisture_7_to_28cm": "sm_7_28",
    "soil_moisture_28_to_100cm": "sm_28_100",
}
_HOURLY_CACHE_COLUMNS = ["temp", "rh", "precip", "dewpoint", "wind", "sm_0_7", "sm_7_28", "sm_28_100"]

DateLike = date | datetime | str | pd.Timestamp
_UNIT = "us"  # datetime resolution of all returned indices (pandas 3 default for parsed dates)


class OpenMeteoError(RuntimeError):
    """The Open-Meteo API returned an error or could not be reached."""


class RateLimitError(OpenMeteoError):
    """HTTP 429 from Open-Meteo (free-tier limits exceeded)."""


class OfflineError(OpenMeteoError):
    """Network access requested while ``config.OFFLINE`` is set."""


# --- provenance bookkeeping ----------------------------------------------------------------------------
_PROVENANCE: dict[str, Any] = {"retrieved_at": None, "newest_obs": None}


def _note_provenance(retrieved_at: datetime | None, newest_obs: pd.Timestamp | None) -> None:
    if retrieved_at is not None:
        prev = _PROVENANCE["retrieved_at"]
        _PROVENANCE["retrieved_at"] = retrieved_at if prev is None else max(prev, retrieved_at)
    if newest_obs is not None and not pd.isna(newest_obs):
        prev_obs = _PROVENANCE["newest_obs"]
        _PROVENANCE["newest_obs"] = newest_obs if prev_obs is None else max(prev_obs, newest_obs)


# --- small helpers -----------------------------------------------------------------------------------
def _as_date(value: DateLike) -> date:
    return pd.Timestamp(value).date()


def _key(lat: float, lon: float) -> tuple[float, float]:
    """Coordinates used for both the request and the cache key (3 decimals ~ 100 m)."""
    return round(float(lat), 3), round(float(lon), 3)


def utc_offset_hours(lat: float, lon: float) -> int:
    """Fixed *standard-time* UTC offset (hours) used for local days at (lat, lon).

    If a configured site (``config.SITES``) lies within 0.5 deg, the standard (non-DST) offset of its IANA
    time zone is used (Europe/Berlin -> +1, Asia/Nicosia -> +2); otherwise ``round(lon / 15)``
    (solar-time zone). Daylight-saving time is never applied (see module docstring).
    """
    for site in config.SITES.values():
        if abs(site.lat - lat) <= 0.5 and abs(site.lon - lon) <= 0.5:
            try:
                zi = ZoneInfo(site.timezone)
                offsets = [zi.utcoffset(datetime(2021, m, 15)) for m in (1, 7)]
                std = min(o for o in offsets if o is not None)
                return int(round(std.total_seconds() / 3600.0))
            except Exception:  # pragma: no cover - tzdata missing
                break
    return int(round(lon / 15.0))


def _etc_zone(offset_h: int) -> str:
    """IANA fixed-offset zone name (note the inverted POSIX sign: Etc/GMT-1 == UTC+1)."""
    if offset_h == 0:
        return "GMT"
    return f"Etc/GMT{'-' if offset_h > 0 else '+'}{abs(offset_h)}"


def _today_local(offset_h: int) -> date:
    return (datetime.now(timezone.utc) + timedelta(hours=offset_h)).date()


def _cache_root() -> Path:
    return Path(config.CACHE_DIR) / "open-meteo"


def _site_dir(lat: float, lon: float, offset_h: int) -> Path:
    klat, klon = _key(lat, lon)
    return _cache_root() / "archive" / f"{ARCHIVE_MODEL}_{klat:.3f}_{klon:.3f}_utc{offset_h:+d}"


def leaf_wet_flag(rh: pd.Series, precip: pd.Series) -> pd.Series:
    """Hourly leaf-wetness proxy (contract heuristic): 1 if RH >= 90 % or precipitation >= 0.1 mm.

    Returns float 0/1 with NaN where neither condition can be evaluated (RH missing and precipitation
    missing or < 0.1 mm). This is a proxy, not a measured leaf-wetness duration.
    """
    rh = pd.to_numeric(rh, errors="coerce")
    precip = pd.to_numeric(precip, errors="coerce")
    wet = (rh >= LEAF_WET_RH_PCT) | (precip >= LEAF_WET_PRECIP_MM)
    unknown = (~wet) & (rh.isna() | precip.isna())
    out = wet.astype("float64")
    out[unknown] = np.nan
    return out


def daily_from_hourly(hourly: pd.DataFrame) -> pd.DataFrame:
    """Aggregate an hourly frame (cache columns) to the derived daily columns.

    * ``sm_0_7, sm_7_28, sm_28_100``: mean of the hourly values of the local day (>= 12 valid hours);
    * ``leaf_wet_hours``: number of wet hours (requires all 24 hours to be evaluable, else NaN).
    """
    if hourly.empty:
        return pd.DataFrame(columns=_SM_COLUMNS + ["leaf_wet_hours"], index=pd.DatetimeIndex([], name="date"))
    day = hourly.index.floor("D")
    sm_cols = [c for c in _SM_COLUMNS if c in hourly.columns]
    out = pd.DataFrame(index=pd.DatetimeIndex(sorted(set(day)), name="date"))
    if sm_cols:
        means = hourly[sm_cols].groupby(day).mean()
        counts = hourly[sm_cols].groupby(day).count()
        means = means.where(counts >= MIN_HOURS_SM_MEAN)
        out = out.join(means)
    for c in _SM_COLUMNS:
        if c not in out.columns:
            out[c] = np.nan
    lw = hourly["leaf_wet"] if "leaf_wet" in hourly.columns else leaf_wet_flag(hourly["rh"], hourly["precip"])
    out["leaf_wet_hours"] = lw.groupby(day).sum(min_count=24)
    out.index.name = "date"
    return out


def _block_frame(block: dict | None, mapping: dict[str, str], index_name: str) -> pd.DataFrame:
    if not block or "time" not in block:
        return pd.DataFrame(columns=list(mapping.values()), index=pd.DatetimeIndex([], name=index_name))
    idx = pd.DatetimeIndex(pd.to_datetime(block["time"]), name=index_name).as_unit(_UNIT)
    data = {}
    for api_name, col in mapping.items():
        values = block.get(api_name)
        if values is None:
            data[col] = np.full(len(idx), np.nan)
        else:
            data[col] = pd.to_numeric(pd.Series(values, dtype="object"), errors="coerce").to_numpy(dtype="float64")
    return pd.DataFrame(data, index=idx)


def _parse_payload(payload: dict) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Open-Meteo JSON -> (daily contract frame, hourly cache frame)."""
    hourly = _block_frame(payload.get("hourly"), _HOURLY_API, "time")
    daily_api = _block_frame(payload.get("daily"), _DAILY_API, "date")
    derived = daily_from_hourly(hourly) if not hourly.empty else pd.DataFrame(index=daily_api.index)
    daily = daily_api.join(derived, how="left")
    for c in DAILY_COLUMNS:
        if c not in daily.columns:
            daily[c] = np.nan
    daily = daily[DAILY_COLUMNS]
    daily.index.name = "date"
    return daily, hourly[_HOURLY_CACHE_COLUMNS]


def _hourly_contract(hourly_cache: pd.DataFrame) -> pd.DataFrame:
    out = hourly_cache.copy()
    out["leaf_wet"] = leaf_wet_flag(out["rh"], out["precip"])
    out = out[HOURLY_COLUMNS]
    out.index.name = "time"
    return out


def _weight(n_vars: int, n_days: int) -> float:
    """Approximate Open-Meteo call weight (> 10 variables or > 14 days count as fractional calls)."""
    return max(1.0, n_vars / 10.0) * max(1.0, n_days / 14.0)


_CALL_LOG: deque[tuple[float, float]] = deque()


def _throttle(weight: float) -> None:
    """Sliding 60 s window limiter for the Open-Meteo free tier (process-local)."""
    limit = max(CALLS_PER_MINUTE, weight)
    while True:
        now = time.monotonic()
        while _CALL_LOG and now - _CALL_LOG[0][0] >= 60.0:
            _CALL_LOG.popleft()
        used = sum(w for _, w in _CALL_LOG)
        if used + weight <= limit:
            break
        wait = 60.0 - (now - _CALL_LOG[0][0]) + 0.2
        log.info("Open-Meteo throttle: waiting %.1f s (%.0f weighted calls in the last minute)", wait, used)
        time.sleep(max(wait, 0.2))
    _CALL_LOG.append((time.monotonic(), weight))


def _http_get_json(url: str, params: dict[str, Any], weight: float = 1.0, retries: int = 2) -> dict:
    """GET JSON from Open-Meteo with throttling and limited retries. Raises OpenMeteoError subclasses."""
    if config.OFFLINE:
        raise OfflineError("AGRODUET_OFFLINE=1: network access disabled")
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        _throttle(weight)
        try:
            resp = requests.get(url, params=params, timeout=HTTP_TIMEOUT_S, headers={"User-Agent": USER_AGENT})
        except (requests.ConnectionError, requests.Timeout) as exc:
            last_exc = exc
            log.warning("Open-Meteo request failed (%s), attempt %d/%d", exc, attempt + 1, retries + 1)
            time.sleep(2.0 * (attempt + 1))
            continue
        if resp.status_code == 429:
            raise RateLimitError(f"Open-Meteo rate limit (HTTP 429): {resp.text[:200]}")
        if resp.status_code >= 500:
            last_exc = OpenMeteoError(f"HTTP {resp.status_code}: {resp.text[:200]}")
            time.sleep(2.0 * (attempt + 1))
            continue
        try:
            payload = resp.json()
        except ValueError as exc:
            raise OpenMeteoError(f"invalid JSON from Open-Meteo: {exc}") from exc
        if resp.status_code != 200 or payload.get("error"):
            raise OpenMeteoError(f"HTTP {resp.status_code}: {payload.get('reason', resp.text[:200])}")
        return payload
    raise OpenMeteoError(f"Open-Meteo unreachable after {retries + 1} attempts: {last_exc}")


# --- archive cache ---------------------------------------------------------------------------------------
def _write_csv_gz(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8", newline="") as fh:
        df.to_csv(fh, float_format="%.6g")
    os.replace(tmp, path)


@lru_cache(maxsize=256)
def _read_csv_cached(path_str: str, mtime_ns: int) -> pd.DataFrame:  # noqa: ARG001 (mtime = cache key)
    df = pd.read_csv(path_str, index_col=0, parse_dates=True)
    df.index = pd.DatetimeIndex(df.index).as_unit(_UNIT)
    return df


def _read_csv(path: Path) -> pd.DataFrame:
    return _read_csv_cached(str(path), path.stat().st_mtime_ns).copy()


def _meta_path(site_dir: Path, year: int) -> Path:
    return site_dir / f"{year}_meta.json"


def _read_meta(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _year_is_fresh(meta: dict, year: int) -> bool:
    """A cached year is reusable if it is final (retrieved > 90 d after year end) or younger than the TTL."""
    try:
        retrieved = datetime.fromisoformat(meta["retrieved_at"])
    except (KeyError, ValueError, TypeError):
        return False
    if retrieved.tzinfo is None:
        retrieved = retrieved.replace(tzinfo=timezone.utc)
    final_after = datetime(year, 12, 31, tzinfo=timezone.utc) + timedelta(days=ERA5_FINAL_AFTER_DAYS)
    if retrieved >= final_after:
        return True
    age_h = (datetime.now(timezone.utc) - retrieved).total_seconds() / 3600.0
    return age_h < RECENT_YEAR_TTL_H


def _fetch_archive_year(lat: float, lon: float, year: int, offset_h: int) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    klat, klon = _key(lat, lon)
    start = date(year, 1, 1)
    end = min(date(year, 12, 31), datetime.now(timezone.utc).date())
    if end < start:
        raise OpenMeteoError(f"year {year} lies in the future")
    params = {
        "latitude": f"{klat:.3f}",
        "longitude": f"{klon:.3f}",
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "daily": ",".join(_DAILY_API),
        "hourly": ",".join(_HOURLY_API),
        "timezone": _etc_zone(offset_h),
        "wind_speed_unit": "ms",
        "models": ARCHIVE_MODEL,
    }
    n_days = (end - start).days + 1
    payload = _http_get_json(config.OPEN_METEO_ARCHIVE_URL, params, weight=_weight(len(_DAILY_API) + len(_HOURLY_API), n_days))
    daily, hourly = _parse_payload(payload)
    valid = daily["precip"].dropna()
    meta = {
        "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "request": {k: v for k, v in params.items() if k not in ("daily", "hourly")},
        "url": config.OPEN_METEO_ARCHIVE_URL,
        "grid_lat": payload.get("latitude"),
        "grid_lon": payload.get("longitude"),
        "grid_elevation_m": payload.get("elevation"),
        "utc_offset_seconds": payload.get("utc_offset_seconds"),
        "last_valid_date": valid.index.max().date().isoformat() if not valid.empty else None,
        "model": ARCHIVE_MODEL,
    }
    return daily, hourly, meta


def _load_year(lat: float, lon: float, year: int, offset_h: int, kind: Literal["daily", "hourly"]) -> tuple[pd.DataFrame | None, str, dict | None]:
    """Return (frame, origin, meta) for one calendar year from cache / network (origin explains which)."""
    site_dir = _site_dir(lat, lon, offset_h)
    path = site_dir / f"{year}_{kind}.csv.gz"
    meta = _read_meta(_meta_path(site_dir, year))
    if path.exists() and meta is not None and _year_is_fresh(meta, year):
        return _read_csv(path), "cache", meta
    if not config.OFFLINE:
        try:
            daily, hourly, new_meta = _fetch_archive_year(lat, lon, year, offset_h)
            _write_csv_gz(daily, site_dir / f"{year}_daily.csv.gz")
            _write_csv_gz(hourly, site_dir / f"{year}_hourly.csv.gz")
            _meta_path(site_dir, year).write_text(json.dumps(new_meta, indent=1), encoding="utf-8")
            return (daily if kind == "daily" else hourly), "network", new_meta
        except (OpenMeteoError, requests.RequestException, OSError) as exc:
            log.warning("Open-Meteo archive %s for %s failed: %s", year, (lat, lon), exc)
    if path.exists():
        return _read_csv(path), "cache-stale", meta
    return None, "missing", None


# --- fixture fallback (offline demos / tests) ------------------------------------------------------------
_FIXTURE_META_FILE = "weather_fixtures_meta.json"


def _fixture_entries(kind: str, lat: float, lon: float) -> list[tuple[Path, dict]]:
    meta = _read_meta(Path(config.FIXTURE_DIR) / _FIXTURE_META_FILE)
    if not meta:
        return []
    out = []
    for fname, entry in meta.get("files", {}).items():
        if entry.get("kind") != kind:
            continue
        if abs(entry["lat"] - lat) <= FIXTURE_MATCH_DEG and abs(entry["lon"] - lon) <= FIXTURE_MATCH_DEG:
            path = Path(config.FIXTURE_DIR) / fname
            if path.exists():
                out.append((path, entry))
    return out


def _fixture_frame(kind: str, lat: float, lon: float, start: pd.Timestamp, end: pd.Timestamp) -> tuple[pd.DataFrame | None, dict | None]:
    frames, used = [], None
    for path, entry in _fixture_entries(kind, lat, lon):
        if pd.Timestamp(entry["end"]) < start.normalize() or pd.Timestamp(entry["start"]) > end:
            continue
        df = _read_csv(path)
        frames.append(df.loc[(df.index >= start) & (df.index <= end)])
        used = entry
    if not frames:
        return None, None
    df = pd.concat(frames)
    return df[~df.index.duplicated(keep="first")].sort_index(), used


# --- forecast -----------------------------------------------------------------------------------------------
def _forecast_payload(lat: float, lon: float, offset_h: int) -> tuple[dict, str] | None:
    klat, klon = _key(lat, lon)
    path = _cache_root() / "forecast" / f"{FORECAST_MODEL}_{klat:.3f}_{klon:.3f}_utc{offset_h:+d}.json"
    cached = _read_meta(path)
    if cached is not None:
        try:
            age_h = (datetime.now(timezone.utc) - datetime.fromisoformat(cached["retrieved_at"])).total_seconds() / 3600.0
        except (KeyError, ValueError, TypeError):
            age_h = math.inf
        if age_h < FORECAST_TTL_H:
            return cached, "cache"
    if not config.OFFLINE:
        params = {
            "latitude": f"{klat:.3f}",
            "longitude": f"{klon:.3f}",
            "daily": ",".join(_DAILY_API),
            "hourly": ",".join(_HOURLY_API),
            "timezone": _etc_zone(offset_h),
            "wind_speed_unit": "ms",
            "past_days": FORECAST_PAST_DAYS,
            "forecast_days": FORECAST_DAYS,
            "models": FORECAST_MODEL,
        }
        try:
            payload = _http_get_json(config.OPEN_METEO_FORECAST_URL, params,
                                     weight=_weight(len(_DAILY_API) + len(_HOURLY_API), FORECAST_PAST_DAYS + FORECAST_DAYS))
            payload["retrieved_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload), encoding="utf-8")
            return payload, "network"
        except (OpenMeteoError, requests.RequestException, OSError) as exc:
            log.warning("Open-Meteo forecast for %s failed: %s", (lat, lon), exc)
    if cached is not None:
        return cached, "cache-stale"
    return None


def _forecast_frames(lat: float, lon: float, offset_h: int) -> tuple[pd.DataFrame, pd.DataFrame, dict] | None:
    got = _forecast_payload(lat, lon, offset_h)
    if got is None:
        return None
    payload, origin = got
    daily, hourly_cache = _parse_payload(payload)
    info = {"origin": origin, "retrieved_at": payload.get("retrieved_at"), "model": FORECAST_MODEL,
            "grid_lat": payload.get("latitude"), "grid_lon": payload.get("longitude")}
    return daily, _hourly_contract(hourly_cache), info


def _fill_recent(df: pd.DataFrame, lat: float, lon: float, offset_h: int, kind: Literal["daily", "hourly"]) -> pd.DataFrame:
    """Fill the trailing archive-latency gap (met variables only) from the forecast API's past days."""
    if df.empty:
        return df
    key_col = "precip" if kind == "daily" else "temp"
    missing = df[key_col].isna()
    if not missing.any():
        return df
    valid_idx = df.index[~missing]
    gap = df.index[missing] if valid_idx.empty else df.index[(df.index > valid_idx.max()) & missing.to_numpy()]
    horizon = pd.Timestamp(_today_local(offset_h) - timedelta(days=FORECAST_PAST_DAYS))
    gap = gap[gap >= horizon]
    if len(gap) == 0:
        return df
    frames = _forecast_frames(lat, lon, offset_h)
    if frames is None:
        return df
    src = frames[0] if kind == "daily" else frames[1]
    cols = _DAILY_MET_COLUMNS if kind == "daily" else _HOURLY_MET_COLUMNS
    common = gap.intersection(src.index)
    common = common[src.loc[common, key_col].notna().to_numpy()] if len(common) else common
    if len(common) == 0:
        return df
    df.loc[common, cols] = src.loc[common, cols].to_numpy()
    df.attrs["filled_from_forecast"] = [str(t.date() if kind == "daily" else t) for t in common]
    df.attrs["forecast_model"] = FORECAST_MODEL
    df.attrs["forecast_origin"] = frames[2]["origin"]          # "cache-stale" = expired forecast (offline)
    df.attrs["forecast_retrieved_at"] = frames[2]["retrieved_at"]
    return df


# --- public API ------------------------------------------------------------------------------------------
def _collect(kind: Literal["daily", "hourly"], lat: float, lon: float, start: date, end: date) -> tuple[pd.DataFrame, dict]:
    offset_h = utc_offset_hours(lat, lon)
    frames: list[pd.DataFrame] = []
    origins: dict[str, list[int]] = {}
    retrieved: list[datetime] = []
    grid: dict[str, Any] = {}
    t0, t1 = pd.Timestamp(start), pd.Timestamp(end) + pd.Timedelta(hours=23)
    for year in range(start.year, end.year + 1):
        df, origin, meta = _load_year(lat, lon, year, offset_h, kind)
        if df is None:
            ys, ye = max(t0, pd.Timestamp(year, 1, 1)), min(t1, pd.Timestamp(year, 12, 31, 23))
            df, meta = _fixture_frame(kind, lat, lon, ys, ye)
            origin = "fixture" if df is not None else "missing"
        if meta:
            grid = {k: meta.get(k) for k in ("grid_lat", "grid_lon", "grid_elevation_m")}
            try:
                retrieved.append(datetime.fromisoformat(meta["retrieved_at"]))
            except (KeyError, ValueError, TypeError):
                pass
        origins.setdefault(origin, []).append(year)
        if df is not None and not df.empty:
            frames.append(df)
    if frames:
        data = pd.concat(frames)
        data = data[~data.index.duplicated(keep="first")].sort_index()
    else:
        data = pd.DataFrame()
    info = {"offset_h": offset_h, "origins": origins, "retrieved_at": max(retrieved) if retrieved else None, **grid}
    return data, info


def _finish(df: pd.DataFrame, info: dict, kind: str, lat: float, lon: float) -> pd.DataFrame:
    df.attrs.update({
        "source": "open-meteo",
        "model": ARCHIVE_MODEL,
        "kind": kind,
        "lat": lat,
        "lon": lon,
        "utc_offset_hours": info["offset_h"],
        "time_reference": f"local standard time UTC{info['offset_h']:+d} (no DST)",
        "origins": {k: v for k, v in info["origins"].items()},
        "retrieved_at": info["retrieved_at"].isoformat() if info.get("retrieved_at") else None,
        "grid_lat": info.get("grid_lat"),
        "grid_lon": info.get("grid_lon"),
        "grid_elevation_m": info.get("grid_elevation_m"),
    })
    key = "precip" if kind == "daily" else "temp"
    valid = df.index[df[key].notna()] if key in df.columns else df.index[:0]
    newest = valid.max() if len(valid) else None
    df.attrs["newest_valid"] = str(newest) if newest is not None else None
    newest_utc = newest - pd.Timedelta(hours=info["offset_h"]) if newest is not None else None
    _note_provenance(info.get("retrieved_at"), newest_utc)
    return df


def get_daily(lat: float, lon: float, start: DateLike, end: DateLike, *, fill_recent: bool = True) -> pd.DataFrame:
    """Daily weather for [start, end] (inclusive, clipped to today) at (lat, lon).

    Returns the contract frame (index ``date``, columns ``DAILY_COLUMNS``) with one row per calendar day;
    days without data are NaN. ``df.attrs`` records provenance (origins per year: ``cache``,
    ``network``, ``cache-stale``, ``fixture``, ``missing``; forecast-filled dates; grid cell).
    """
    start_d, end_d = _as_date(start), _as_date(end)
    if end_d < start_d:
        raise ValueError(f"end {end_d} before start {start_d}")
    offset_h = utc_offset_hours(lat, lon)
    end_d = min(end_d, _today_local(offset_h))
    idx = pd.date_range(start_d, max(end_d, start_d), freq="D", name="date").as_unit(_UNIT)
    if end_d < start_d:
        idx = idx[:0]
    data, info = _collect("daily", lat, lon, start_d, max(end_d, start_d))
    out = data.reindex(idx) if not data.empty else pd.DataFrame(index=idx, columns=DAILY_COLUMNS, dtype="float64")
    for c in DAILY_COLUMNS:
        if c not in out.columns:
            out[c] = np.nan
    out = out[DAILY_COLUMNS].astype("float64")
    out.index.name = "date"
    if fill_recent:
        out = _fill_recent(out, lat, lon, offset_h, "daily")
    return _finish(out, info, "daily", lat, lon)


def get_hourly(lat: float, lon: float, start: DateLike, end: DateLike, *, fill_recent: bool = True) -> pd.DataFrame:
    """Hourly weather from ``start`` 00:00 to ``end`` 23:00 local standard time (inclusive, clipped to now).

    Contract frame: index ``time``, columns ``HOURLY_COLUMNS`` (``leaf_wet`` derived, 0/1 float).
    """
    start_d, end_d = _as_date(start), _as_date(end)
    if end_d < start_d:
        raise ValueError(f"end {end_d} before start {start_d}")
    offset_h = utc_offset_hours(lat, lon)
    end_d = min(end_d, _today_local(offset_h))
    idx = pd.date_range(pd.Timestamp(start_d), pd.Timestamp(end_d) + pd.Timedelta(hours=23), freq="h", name="time").as_unit(_UNIT)
    data, info = _collect("hourly", lat, lon, start_d, max(end_d, start_d))
    if data.empty:
        cache = pd.DataFrame(index=idx, columns=_HOURLY_CACHE_COLUMNS, dtype="float64")
    else:
        cache = data.reindex(idx)
        for c in _HOURLY_CACHE_COLUMNS:
            if c not in cache.columns:
                cache[c] = np.nan
    out = _hourly_contract(cache[_HOURLY_CACHE_COLUMNS].astype("float64"))
    if fill_recent:
        out = _fill_recent(out, lat, lon, offset_h, "hourly")
    return _finish(out, info, "hourly", lat, lon)


def _empty_forecast(kind: str) -> pd.DataFrame:
    cols = DAILY_COLUMNS if kind == "daily" else HOURLY_COLUMNS
    name = "date" if kind == "daily" else "time"
    df = pd.DataFrame(columns=cols, index=pd.DatetimeIndex([], name=name), dtype="float64")
    df.attrs.update({"source": "open-meteo-forecast", "missing": True})
    return df


def get_forecast_daily(lat: float, lon: float, days: int = 7) -> pd.DataFrame:
    """Daily forecast for today (local standard time) and the following ``days - 1`` days (max 16).

    Soil-moisture columns come from the forecast model (not ERA5-Land): do not compare them with the
    ERA5-Land climatology. Returns an empty frame (``attrs["missing"]``) if neither network nor cache
    is available; ``attrs["stale"]`` is True when an expired cached forecast was used.
    """
    offset_h = utc_offset_hours(lat, lon)
    frames = _forecast_frames(lat, lon, offset_h)
    if frames is None:
        return _empty_forecast("daily")
    daily, _, info = frames
    today = pd.Timestamp(_today_local(offset_h))
    out = daily.loc[daily.index >= today].iloc[: max(0, min(days, FORECAST_DAYS))].copy()
    out.index.name = "date"
    out.attrs.update({"source": "open-meteo-forecast", "stale": info["origin"] == "cache-stale",
                      "soil_moisture_model": f"forecast model {FORECAST_MODEL} (not ERA5-Land)", **info})
    return out


def get_forecast_hourly(lat: float, lon: float, days: int = 3) -> pd.DataFrame:
    """Hourly forecast from today 00:00 local standard time for ``days`` days (max 16)."""
    offset_h = utc_offset_hours(lat, lon)
    frames = _forecast_frames(lat, lon, offset_h)
    if frames is None:
        return _empty_forecast("hourly")
    _, hourly, info = frames
    t0 = pd.Timestamp(_today_local(offset_h))
    t1 = t0 + pd.Timedelta(days=max(0, min(days, FORECAST_DAYS)))
    out = hourly.loc[(hourly.index >= t0) & (hourly.index < t1)].copy()
    out.index.name = "time"
    out.attrs.update({"source": "open-meteo-forecast", "stale": info["origin"] == "cache-stale", **info})
    return out


def weather_source_ref(data: pd.DataFrame | None = None) -> DataSourceRef:
    """Provenance record for the weather data (ERA5 / ERA5-Land via Open-Meteo, CC BY 4.0).

    ``retrieved_at`` / ``freshness_hours`` come from ``data.attrs`` when a frame returned by this module
    is passed, otherwise from the most recent data loaded in this process (None if nothing loaded).
    """
    retrieved: datetime | None = None
    newest_utc: pd.Timestamp | None = None   # tz-naive UTC
    if data is not None and getattr(data, "attrs", None):
        if data.attrs.get("retrieved_at"):
            retrieved = datetime.fromisoformat(data.attrs["retrieved_at"])
        if data.attrs.get("newest_valid"):
            offset_h = int(data.attrs.get("utc_offset_hours") or 0)
            newest_utc = pd.Timestamp(data.attrs["newest_valid"]) - pd.Timedelta(hours=offset_h)
    else:
        retrieved = _PROVENANCE["retrieved_at"]
        newest_utc = _PROVENANCE["newest_obs"]
    freshness = None
    if newest_utc is not None:
        now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
        freshness = round(max(0.0, (now_utc - newest_utc.to_pydatetime()).total_seconds() / 3600.0), 1)
    if retrieved is not None and retrieved.tzinfo is None:
        retrieved = retrieved.replace(tzinfo=timezone.utc)
    return DataSourceRef(
        id="open-meteo-era5",
        name="ERA5 / ERA5-Land reanalysis (archive) and weather forecasts via Open-Meteo",
        provider="Open-Meteo.com; reanalysis by ECMWF / Copernicus Climate Change Service (C3S)",
        url="https://open-meteo.com/en/docs/historical-weather-api",
        license="CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/), Open-Meteo.com; contains modified Copernicus Climate Change "
                "Service information",
        retrieved_at=retrieved,
        freshness_hours=freshness,
        nostradamus_component=None,
    )


# --- fixture builder (run once; tests and other modules reuse the files) -------------------------------------
FIXTURE_SPECS: list[dict[str, str]] = [
    {"file": "weather_daily_dlg.csv", "kind": "daily", "site_id": "dlg-bernburg", "start": "1991-01-01", "end": "2025-12-31"},
    {"file": "weather_daily_ach.csv", "kind": "daily", "site_id": "ari-acheleia", "start": "1991-01-01", "end": "2025-12-31"},
    {"file": "weather_hourly_dlg_2024.csv", "kind": "hourly", "site_id": "dlg-bernburg", "start": "2024-03-01", "end": "2024-07-31"},
    {"file": "weather_hourly_dlg_2018.csv", "kind": "hourly", "site_id": "dlg-bernburg", "start": "2018-03-01", "end": "2018-07-31"},
    {"file": "weather_hourly_ach_2025.csv", "kind": "hourly", "site_id": "ari-acheleia", "start": "2025-01-01", "end": "2025-05-31"},
]


def build_fixtures(out_dir: Path | None = None, specs: Iterable[dict[str, str]] = FIXTURE_SPECS) -> dict:
    """Download (or read from cache) the fixture periods and write them + ``weather_fixtures_meta.json``."""
    out_dir = Path(out_dir or config.FIXTURE_DIR)
    out_dir.mkdir(parents=True, exist_ok=True)
    meta: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "generator": "python -m agroduet.data.weather fixtures",
        "source": weather_source_ref().model_dump(mode="json", exclude={"retrieved_at", "freshness_hours"}),
        "archive_model": ARCHIVE_MODEL,
        "files": {},
    }
    for spec in specs:
        site = config.SITES[spec["site_id"]]
        getter = get_daily if spec["kind"] == "daily" else get_hourly
        df = getter(site.lat, site.lon, spec["start"], spec["end"], fill_recent=False)
        if spec["kind"] == "hourly":
            df["leaf_wet"] = df["leaf_wet"].astype("Int64")
        else:
            df["leaf_wet_hours"] = df["leaf_wet_hours"].astype("Int64")
        df.to_csv(out_dir / spec["file"], float_format="%.6g", lineterminator="\n")
        meta["files"][spec["file"]] = {
            "kind": spec["kind"],
            "site_id": site.id,
            "lat": site.lat,
            "lon": site.lon,
            "start": spec["start"],
            "end": spec["end"],
            "rows": int(len(df)),
            "missing_values": {c: int(df[c].isna().sum()) for c in df.columns},
            "utc_offset_hours": df.attrs.get("utc_offset_hours"),
            "time_reference": df.attrs.get("time_reference"),
            "grid_lat": df.attrs.get("grid_lat"),
            "grid_lon": df.attrs.get("grid_lon"),
            "grid_elevation_m": df.attrs.get("grid_elevation_m"),
            "origins": df.attrs.get("origins"),
            "retrieved_at": df.attrs.get("retrieved_at"),
        }
        log.info("wrote %s (%d rows)", spec["file"], len(df))
    (out_dir / _FIXTURE_META_FILE).write_text(json.dumps(meta, indent=1), encoding="utf-8")
    return meta


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m agroduet.data.weather", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_fix = sub.add_parser("fixtures", help="download/refresh tests/fixtures/weather_* (needs network once)")
    p_fix.add_argument("--out", default=None, help="output directory (default: tests/fixtures)")
    p_day = sub.add_parser("daily", help="print daily data")
    for p in (p_day,):
        p.add_argument("lat", type=float)
        p.add_argument("lon", type=float)
        p.add_argument("start")
        p.add_argument("end")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if args.cmd == "fixtures":
        meta = build_fixtures(Path(args.out) if args.out else None)
        print(json.dumps({k: {kk: vv for kk, vv in v.items() if kk in ("rows", "grid_lat", "grid_lon")} for k, v in meta["files"].items()}, indent=1))
    elif args.cmd == "daily":
        df = get_daily(args.lat, args.lon, args.start, args.end)
        print(df.to_string())
        print(json.dumps(df.attrs, indent=1, default=str))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())
