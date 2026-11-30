# SPDX-License-Identifier: Apache-2.0
"""Re-create the B2 (disease + phenology) weather fixtures from the Open-Meteo historical API.

Usage (from ``prototype/``)::

    .venv/Scripts/python.exe tests/fixtures/disease_make_fixtures.py

Source: Open-Meteo historical weather API (ERA5 / ERA5-Land reanalysis, "best_match" model mix),
licence CC BY 4.0, https://open-meteo.com/en/docs/historical-weather-api . Location: DLG
International Crop Production Center Bernburg-Strenzfeld (51.812 N, 11.707 E); Open-Meteo snaps
the request to its nearest grid cell (reported in the cached JSON).

Two winter-cereal seasons are written (1 Sep - 31 Aug, so that a 24 Sep barley sowing and a late
July / August maturity are both covered):

* ``disease_dlg_hourly_<season>.csv`` - index ``time`` (tz-naive local time; Open-Meteo applied one
  fixed offset to these requests - UTC+1, i.e. CET without daylight-saving time, as reported by
  ``utc_offset_seconds`` = 3600 in the cached responses - so timestamps are continuous),
  columns ``temp, rh, precip, dewpoint, wind, leaf_wet, sm_0_7`` (docs/CONTRACT.md section 0).
* ``disease_dlg_daily_<season>.csv`` - index ``date``, columns ``tmin, tmax, tmean, precip, rh_mean,
  et0, sm_0_7, sm_7_28, sm_28_100, leaf_wet_hours, wind_mean``. tmin/tmax/tmean/precip/et0 are the
  API's daily aggregates; rh_mean, leaf_wet_hours, wind_mean and sm_* are aggregated here from the
  hourly series.

``leaf_wet`` is derived exactly as in the contract: 1 if rh >= 90 % or precip >= 0.1 mm, else 0
(a proxy - no leaf-wetness sensor is involved).

A third, temperature-only file ``disease_dlg_daily_temp_2004_2025.csv`` (index ``date``; ``tmin, tmax,
tmean``; 1 Sep 2004 - 31 Aug 2025) feeds the phenology calibration/validation against DWD
phenological observations (see ``disease_make_dwd_fixture.py`` and
``agroduet/disease/phenology_calibration.py``).

The raw JSON responses are cached in ``config.CACHE_DIR / "open-meteo"`` so re-running the script
does not hit the network again (three HTTP requests in total).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd
import requests

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agroduet import config  # noqa: E402

SITE = config.SITES["dlg-bernburg"]
SEASONS: dict[str, tuple[str, str]] = {
    "2017_2018": ("2017-09-01", "2018-08-31"),
    "2023_2024": ("2023-09-01", "2024-08-31"),
}
HOURLY_VARS = [
    "temperature_2m", "relative_humidity_2m", "precipitation", "dew_point_2m", "wind_speed_10m",
    "soil_moisture_0_to_7cm", "soil_moisture_7_to_28cm", "soil_moisture_28_to_100cm",
]
DAILY_VARS = [
    "temperature_2m_max", "temperature_2m_min", "temperature_2m_mean", "precipitation_sum",
    "et0_fao_evapotranspiration",
]
OUT_DIR = Path(__file__).resolve().parent


def _fetch(season: str, start: str, end: str) -> dict:
    """Return the Open-Meteo archive JSON for one season (cached on disk)."""
    cache_dir = Path(config.CACHE_DIR) / "open-meteo"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / f"disease_dlg_{season}.json"
    if cache_file.exists():
        return json.loads(cache_file.read_text(encoding="utf-8"))
    params = {
        "latitude": SITE.lat,
        "longitude": SITE.lon,
        "start_date": start,
        "end_date": end,
        "hourly": ",".join(HOURLY_VARS),
        "daily": ",".join(DAILY_VARS),
        "wind_speed_unit": "ms",
        "timezone": SITE.timezone,
    }
    resp = requests.get(config.OPEN_METEO_ARCHIVE_URL, params=params, timeout=120)
    resp.raise_for_status()
    data = resp.json()
    cache_file.write_text(json.dumps(data), encoding="utf-8")
    return data


def build_frames(data: dict) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Convert one Open-Meteo JSON response into contract-shaped hourly and daily DataFrames."""
    h = data["hourly"]
    hourly = pd.DataFrame(
        {
            "temp": h["temperature_2m"],
            "rh": h["relative_humidity_2m"],
            "precip": h["precipitation"],
            "dewpoint": h["dew_point_2m"],
            "wind": h["wind_speed_10m"],
            "sm_0_7": h["soil_moisture_0_to_7cm"],
            "_sm_7_28": h["soil_moisture_7_to_28cm"],
            "_sm_28_100": h["soil_moisture_28_to_100cm"],
        },
        index=pd.DatetimeIndex(pd.to_datetime(h["time"]), name="time"),
    ).astype(float)
    hourly = hourly[~hourly.index.duplicated(keep="first")]
    hourly["leaf_wet"] = ((hourly["rh"] >= 90.0) | (hourly["precip"] >= 0.1)).astype(int)

    d = data["daily"]
    daily = pd.DataFrame(
        {
            "tmin": d["temperature_2m_min"],
            "tmax": d["temperature_2m_max"],
            "tmean": d["temperature_2m_mean"],
            "precip": d["precipitation_sum"],
            "et0": d["et0_fao_evapotranspiration"],
        },
        index=pd.DatetimeIndex(pd.to_datetime(d["time"]), name="date"),
    ).astype(float)
    by_day = hourly.groupby(hourly.index.normalize())
    daily["rh_mean"] = by_day["rh"].mean()
    daily["sm_0_7"] = by_day["sm_0_7"].mean()
    daily["sm_7_28"] = by_day["_sm_7_28"].mean()
    daily["sm_28_100"] = by_day["_sm_28_100"].mean()
    daily["leaf_wet_hours"] = by_day["leaf_wet"].sum().astype(float)
    daily["wind_mean"] = by_day["wind"].mean()
    daily = daily[["tmin", "tmax", "tmean", "precip", "rh_mean", "et0", "sm_0_7", "sm_7_28",
                   "sm_28_100", "leaf_wet_hours", "wind_mean"]]

    hourly = hourly[["temp", "rh", "precip", "dewpoint", "wind", "leaf_wet", "sm_0_7"]]
    hourly = hourly.round({"temp": 1, "rh": 0, "precip": 1, "dewpoint": 1, "wind": 1, "sm_0_7": 3})
    daily = daily.round({"tmin": 1, "tmax": 1, "tmean": 1, "precip": 1, "rh_mean": 1, "et0": 2,
                         "sm_0_7": 3, "sm_7_28": 3, "sm_28_100": 3, "leaf_wet_hours": 0,
                         "wind_mean": 1})
    return hourly, daily


TEMP_SERIES = ("2004-09-01", "2025-08-31")


def make_temperature_series() -> pd.DataFrame:
    """Daily tmin/tmax/tmean for the DLG grid cell, 2004-09-01..2025-08-31 (one request, cached)."""
    cache_dir = Path(config.CACHE_DIR) / "open-meteo"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / "disease_dlg_daily_temp_2004_2025.json"
    if cache_file.exists():
        data = json.loads(cache_file.read_text(encoding="utf-8"))
    else:
        params = {
            "latitude": SITE.lat,
            "longitude": SITE.lon,
            "start_date": TEMP_SERIES[0],
            "end_date": TEMP_SERIES[1],
            "daily": "temperature_2m_max,temperature_2m_min,temperature_2m_mean",
            "timezone": SITE.timezone,
        }
        resp = requests.get(config.OPEN_METEO_ARCHIVE_URL, params=params, timeout=120)
        resp.raise_for_status()
        data = resp.json()
        cache_file.write_text(json.dumps(data), encoding="utf-8")
    d = data["daily"]
    df = pd.DataFrame(
        {"tmin": d["temperature_2m_min"], "tmax": d["temperature_2m_max"],
         "tmean": d["temperature_2m_mean"]},
        index=pd.DatetimeIndex(pd.to_datetime(d["time"]), name="date"),
    ).astype(float).round(1)
    df.to_csv(OUT_DIR / "disease_dlg_daily_temp_2004_2025.csv", date_format="%Y-%m-%d")
    print(f"temperature series: {len(df)} days, NaN={int(df.isna().sum().sum())}")
    return df


def main() -> None:
    """Download (or read from cache) both seasons and write the CSV fixtures."""
    for season, (start, end) in SEASONS.items():
        data = _fetch(season, start, end)
        hourly, daily = build_frames(data)
        hourly.to_csv(OUT_DIR / f"disease_dlg_hourly_{season}.csv", date_format="%Y-%m-%dT%H:%M")
        daily.to_csv(OUT_DIR / f"disease_dlg_daily_{season}.csv", date_format="%Y-%m-%d")
        print(f"{season}: grid cell {data['latitude']:.4f}N {data['longitude']:.4f}E "
              f"{data.get('elevation')} m, {len(hourly)} hourly rows, {len(daily)} daily rows, "
              f"NaN hourly={int(hourly.isna().sum().sum())} daily={int(daily.isna().sum().sum())}")
    make_temperature_series()


if __name__ == "__main__":
    main()
