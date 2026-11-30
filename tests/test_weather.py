# SPDX-License-Identifier: Apache-2.0
"""Tests for agroduet.data.weather (offline: fixtures + mocked Open-Meteo responses).

Tests marked ``network`` call the live Open-Meteo API and are skipped with AGRODUET_OFFLINE=1.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from agroduet import config
from agroduet.data import weather as w

FIX = config.FIXTURE_DIR
DAILY_FIXTURES = {"dlg": "weather_daily_dlg.csv", "ach": "weather_daily_ach.csv"}
HOURLY_FIXTURES = {
    "weather_hourly_dlg_2024.csv": ("dlg", "2024-03-01", "2024-07-31"),
    "weather_hourly_dlg_2018.csv": ("dlg", "2018-03-01", "2018-07-31"),
    "weather_hourly_ach_2025.csv": ("ach", "2025-01-01", "2025-05-31"),
}
SITE = {"dlg": config.SITES["dlg-bernburg"], "ach": config.SITES["ari-acheleia"]}


def _read(name: str) -> pd.DataFrame:
    return pd.read_csv(FIX / name, index_col=0, parse_dates=True)


# ================================================================================ fixtures (contract)
@pytest.mark.parametrize("site", ["dlg", "ach"])
def test_daily_fixture_contract(site):
    df = _read(DAILY_FIXTURES[site])
    assert list(df.columns) == w.DAILY_COLUMNS
    assert df.index.name == "date"
    expected = pd.date_range("1991-01-01", "2025-12-31", freq="D")
    assert df.index.equals(pd.DatetimeIndex(expected, name="date"))
    assert not df.isna().any().any()
    assert (df["tmin"] <= df["tmean"] + 1e-9).all() and (df["tmean"] <= df["tmax"] + 1e-9).all()
    assert (df["precip"] >= 0).all() and (df["et0"] >= 0).all() and (df["wind_mean"] >= 0).all()
    assert df["rh_mean"].between(0, 100).all()
    assert df["leaf_wet_hours"].between(0, 24).all()
    for c in ("sm_0_7", "sm_7_28", "sm_28_100"):
        assert df[c].between(0.0, 0.7).all()


def test_daily_fixture_climatology_is_plausible():
    """Plausibility only (ERA5 grid cells vs. site normals); the measured values are reported, not tuned."""
    dlg = _read(DAILY_FIXTURES["dlg"]).loc["1991":"2020"]
    ach = _read(DAILY_FIXTURES["ach"]).loc["1991":"2020"]
    p_dlg = dlg["precip"].groupby(dlg.index.year).sum().mean()
    p_ach = ach["precip"].groupby(ach.index.year).sum().mean()
    assert 400 < p_dlg < 750          # site normal 511 mm (rain shadow of the Harz)
    assert 9.0 < dlg["tmean"].mean() < 11.5
    assert 250 < p_ach < 550          # site normal 420 mm
    winter_share = ach["precip"][ach.index.month.isin([10, 11, 12, 1, 2, 3])].sum() / ach["precip"].sum()
    assert winter_share > 0.8         # ~90 % of the rain falls Oct-Mar


@pytest.mark.parametrize("name", list(HOURLY_FIXTURES))
def test_hourly_fixture_contract_and_consistency(name):
    site, start, end = HOURLY_FIXTURES[name]
    h = _read(name)
    assert list(h.columns) == w.HOURLY_COLUMNS
    assert h.index.name == "time"
    expected = pd.date_range(start, pd.Timestamp(end) + pd.Timedelta(hours=23), freq="h")
    assert h.index.equals(pd.DatetimeIndex(expected, name="time"))  # unique, no DST gaps (fixed offset)
    assert not h.isna().any().any()
    assert set(h["leaf_wet"].unique()) <= {0, 1}
    derived = ((h["rh"] >= 90) | (h["precip"] >= 0.1)).astype(int)
    assert (derived == h["leaf_wet"]).all()
    d = _read(DAILY_FIXTURES[site]).loc[start:end]
    day = h.index.floor("D")
    np.testing.assert_allclose(h["precip"].groupby(day).sum().to_numpy(), d["precip"].to_numpy(), atol=1e-6)
    np.testing.assert_array_equal(h["leaf_wet"].groupby(day).sum().to_numpy(), d["leaf_wet_hours"].to_numpy())
    np.testing.assert_allclose(h["sm_0_7"].groupby(day).mean().to_numpy(), d["sm_0_7"].to_numpy(), atol=1e-5)


def test_fixture_meta_matches_sites():
    meta = json.loads((FIX / "weather_fixtures_meta.json").read_text(encoding="utf-8"))
    assert meta["archive_model"] == "era5_seamless"
    files = meta["files"]
    for name, site in [(DAILY_FIXTURES["dlg"], "dlg"), (DAILY_FIXTURES["ach"], "ach")] + [(n, s[0]) for n, s in HOURLY_FIXTURES.items()]:
        assert files[name]["lat"] == SITE[site].lat and files[name]["lon"] == SITE[site].lon
        assert files[name]["utc_offset_hours"] == (1 if site == "dlg" else 2)
        assert sum(files[name]["missing_values"].values()) == 0
    assert "CC BY 4.0" in meta["source"]["license"]


# ================================================================================ pure helpers
def test_leaf_wet_flag_rules():
    rh = pd.Series([95, 50, 89.9, np.nan, np.nan, 90])
    pr = pd.Series([0.0, 0.1, 0.05, 0.2, 0.0, np.nan])
    out = w.leaf_wet_flag(rh, pr)
    np.testing.assert_array_equal(out.to_numpy()[:5], [1.0, 1.0, 0.0, 1.0, np.nan])
    assert out.iloc[5] == 1.0  # RH alone decides when precipitation is missing


def test_daily_from_hourly_aggregation():
    idx = pd.date_range("2020-06-01", periods=48, freq="h")
    h = pd.DataFrame({"rh": [95.0] * 6 + [50.0] * 18 + [50.0] * 24, "precip": 0.0,
                      "sm_0_7": 0.2, "sm_7_28": 0.25, "sm_28_100": 0.3}, index=idx)
    h.loc[idx[30], "precip"] = 1.0
    h.loc[idx[40:47], "sm_0_7"] = np.nan   # 17 valid hours on day 2 -> still a mean
    h.loc[idx[24:37], "sm_7_28"] = np.nan  # 11 valid hours -> NaN
    d = w.daily_from_hourly(h)
    assert d.index.name == "date" and len(d) == 2
    assert list(d["leaf_wet_hours"]) == [6.0, 1.0]
    assert d["sm_0_7"].iloc[1] == pytest.approx(0.2)
    assert np.isnan(d["sm_7_28"].iloc[1]) and d["sm_7_28"].iloc[0] == pytest.approx(0.25)


def test_utc_offset_and_zone_names():
    assert w.utc_offset_hours(51.812, 11.707) == 1      # Europe/Berlin standard time
    assert w.utc_offset_hours(34.727, 32.470) == 2      # Asia/Nicosia standard time
    assert w.utc_offset_hours(48.0, 100.0) == 7         # no site nearby: round(lon / 15)
    assert w.utc_offset_hours(40.0, -75.0) == -5
    assert w._etc_zone(1) == "Etc/GMT-1" and w._etc_zone(-5) == "Etc/GMT+5" and w._etc_zone(0) == "GMT"


def test_call_weight_estimate():
    assert w._weight(15, 365) == pytest.approx(1.5 * 365 / 14)
    assert w._weight(3, 3) == 1.0


def test_year_freshness_rules():
    now = datetime.now(timezone.utc)
    assert w._year_is_fresh({"retrieved_at": "2024-06-01T00:00:00+00:00"}, 2023)        # final
    assert not w._year_is_fresh({"retrieved_at": "2024-01-15T00:00:00+00:00"}, 2023)    # ERA5T, old
    assert w._year_is_fresh({"retrieved_at": now.isoformat()}, now.year)                 # recent
    assert not w._year_is_fresh({"retrieved_at": (now - timedelta(hours=13)).isoformat()}, now.year)
    assert not w._year_is_fresh({}, 2020)


# ================================================================================ mocked Open-Meteo
FIXED_TODAY = date(2026, 11, 30)
LATENCY_DAYS = 6


def _fake_payload(url: str, params: dict) -> dict:
    """Synthetic Open-Meteo response honouring the request period (archive or forecast)."""
    forecast = url == config.OPEN_METEO_FORECAST_URL
    if forecast:
        start = FIXED_TODAY - timedelta(days=int(params["past_days"]))
        end = FIXED_TODAY + timedelta(days=int(params["forecast_days"]) - 1)
    else:
        start, end = date.fromisoformat(params["start_date"]), date.fromisoformat(params["end_date"])
    days = pd.date_range(start, end, freq="D")
    hours = pd.date_range(start, pd.Timestamp(end) + pd.Timedelta(hours=23), freq="h")
    lag_cut = pd.Timestamp(FIXED_TODAY - timedelta(days=LATENCY_DAYS))
    avail_d = [forecast or t <= lag_cut for t in days]
    avail_h = [forecast or t < lag_cut + pd.Timedelta(days=1) for t in hours]
    p_day = 9.9 if forecast else 0.5

    def col(value, avail):
        return [value if a else None for a in avail]

    daily = {"time": [t.strftime("%Y-%m-%d") for t in days],
             "temperature_2m_max": col(12.0, avail_d), "temperature_2m_min": col(2.0, avail_d),
             "temperature_2m_mean": col(7.0, avail_d), "precipitation_sum": col(p_day, avail_d),
             "relative_humidity_2m_mean": col(70.0, avail_d), "et0_fao_evapotranspiration": col(1.5, avail_d),
             "wind_speed_10m_mean": col(3.0, avail_d)}
    rh = [95.0 if t.hour < 6 else 50.0 for t in hours]
    pr = [p_day if t.hour == 12 else 0.0 for t in hours]
    hourly = {"time": [t.strftime("%Y-%m-%dT%H:%M") for t in hours],
              "temperature_2m": col(7.0, avail_h), "relative_humidity_2m": [r if a else None for r, a in zip(rh, avail_h)],
              "dew_point_2m": col(1.0, avail_h), "precipitation": [p if a else None for p, a in zip(pr, avail_h)],
              "wind_speed_10m": col(3.0, avail_h), "soil_moisture_0_to_7cm": col(0.11 if forecast else 0.3, avail_h),
              "soil_moisture_7_to_28cm": col(0.25, avail_h), "soil_moisture_28_to_100cm": col(0.2, avail_h)}
    return {"latitude": 51.8, "longitude": 11.7, "elevation": 88.0, "utc_offset_seconds": 3600,
            "daily": daily, "hourly": hourly}


@pytest.fixture()
def mocked(monkeypatch, tmp_path):
    calls: list[tuple[str, dict]] = []

    def fake_http(url, params, weight=1.0, retries=2):
        if config.OFFLINE:
            raise w.OfflineError("offline")
        calls.append((url, dict(params)))
        return _fake_payload(url, params)

    monkeypatch.setattr(config, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(config, "OFFLINE", False)
    monkeypatch.setattr(w, "_http_get_json", fake_http)
    monkeypatch.setattr(w, "_today_local", lambda offset_h: FIXED_TODAY)
    return calls


def test_get_daily_fetches_once_then_uses_cache(mocked):
    df = w.get_daily(51.812, 11.707, "2019-01-01", "2019-01-10")
    assert list(df.columns) == w.DAILY_COLUMNS and df.index.name == "date" and len(df) == 10
    assert len(mocked) == 1
    req = mocked[0][1]
    assert req["models"] == "era5_seamless" and req["timezone"] == "Etc/GMT-1" and req["wind_speed_unit"] == "ms"
    assert req["start_date"] == "2019-01-01" and req["end_date"] == "2019-12-31"   # whole year cached
    assert df["leaf_wet_hours"].eq(7.0).all() and np.allclose(df["sm_0_7"], 0.3)
    assert df.attrs["origins"] == {"network": [2019]}
    again = w.get_daily(51.812, 11.707, "2019-03-01", "2019-03-05")
    assert len(mocked) == 1 and again.attrs["origins"] == {"cache": [2019]}
    files = sorted(p.name for p in (config.CACHE_DIR / "open-meteo" / "archive").rglob("*") if p.is_file())
    assert files == ["2019_daily.csv.gz", "2019_hourly.csv.gz", "2019_meta.json"]


def test_get_daily_fills_archive_latency_from_forecast(mocked):
    start = FIXED_TODAY - timedelta(days=20)
    df = w.get_daily(51.812, 11.707, start, FIXED_TODAY)
    assert len(df) == 21 and df["precip"].notna().all()
    filled = df.attrs["filled_from_forecast"]
    assert len(filled) == LATENCY_DAYS and filled[-1] == FIXED_TODAY.isoformat()
    assert (df.loc[pd.to_datetime(filled), "precip"] == 9.9).all()            # forecast values
    assert df.loc[pd.to_datetime(filled), "sm_0_7"].isna().all()               # soil moisture not mixed
    assert (df.drop(index=pd.to_datetime(filled))["precip"] == 0.5).all()      # archive values kept
    urls = [u for u, _ in mocked]
    assert config.OPEN_METEO_FORECAST_URL in urls
    raw = w.get_daily(51.812, 11.707, start, FIXED_TODAY, fill_recent=False)
    assert raw["precip"].isna().sum() == LATENCY_DAYS


def test_get_hourly_contract_with_mock(mocked):
    h = w.get_hourly(51.812, 11.707, "2018-06-01", "2018-06-02")
    assert list(h.columns) == w.HOURLY_COLUMNS and h.index.name == "time" and len(h) == 48
    assert h["leaf_wet"].sum() == 14 and h.index.is_unique
    d = w.get_daily(51.812, 11.707, "2018-06-01", "2018-06-02")
    assert len(mocked) == 1  # daily and hourly come from the same cached yearly request


def test_forecast_functions_with_mock(mocked):
    fd = w.get_forecast_daily(51.812, 11.707, days=7)
    assert len(fd) == 7 and fd.index[0] == pd.Timestamp(FIXED_TODAY) and list(fd.columns) == w.DAILY_COLUMNS
    assert "not ERA5-Land" in fd.attrs["soil_moisture_model"]
    fh = w.get_forecast_hourly(51.812, 11.707, days=3)
    assert len(fh) == 72 and fh.index[0] == pd.Timestamp(FIXED_TODAY) and list(fh.columns) == w.HOURLY_COLUMNS
    assert len(mocked) == 1  # one cached forecast request serves both


def test_offline_uses_cache_then_fixtures(mocked, monkeypatch):
    w.get_daily(51.812, 11.707, "2019-01-01", "2019-01-02")      # fill cache for 2019
    n = len(mocked)
    monkeypatch.setattr(config, "OFFLINE", True)
    cached = w.get_daily(51.812, 11.707, "2019-01-01", "2019-01-02")
    assert cached.attrs["origins"] == {"cache": [2019]}
    fx = w.get_daily(51.812, 11.707, "2018-06-01", "2018-06-30")  # not cached -> test fixture
    assert fx.attrs["origins"] == {"fixture": [2018]}
    ref = _read(DAILY_FIXTURES["dlg"]).loc["2018-06-01":"2018-06-30"]
    pd.testing.assert_frame_equal(fx, ref.astype("float64"), check_freq=False, check_names=False)
    hx = w.get_hourly(51.81, 11.70, "2024-05-01", "2024-05-01")    # nearby field coordinates
    assert hx.attrs["origins"] == {"fixture": [2024]} and hx["temp"].notna().all()
    nowhere = w.get_daily(10.0, 10.0, "2018-06-01", "2018-06-03")
    assert nowhere.isna().all().all() and nowhere.attrs["origins"] == {"missing": [2018]}
    assert w.get_forecast_daily(10.0, 10.0).attrs.get("missing") is True
    assert len(mocked) == n  # no network call while offline


def test_network_failure_falls_back_to_stale_cache(mocked, monkeypatch):
    w.get_daily(51.812, 11.707, "2019-01-01", "2019-01-02")
    meta_path = next((config.CACHE_DIR / "open-meteo" / "archive").rglob("2019_meta.json"))
    meta = json.loads(meta_path.read_text())
    meta["retrieved_at"] = "2020-01-01T00:00:00+00:00"   # ERA5T period, not final -> refetch wanted
    meta_path.write_text(json.dumps(meta))

    def broken(url, params, weight=1.0, retries=2):
        raise w.OpenMeteoError("HTTP 503")

    monkeypatch.setattr(w, "_http_get_json", broken)
    df = w.get_daily(51.812, 11.707, "2019-01-01", "2019-01-02")
    assert df.attrs["origins"] == {"cache-stale": [2019]} and df["precip"].notna().all()


def test_weather_source_ref(mocked):
    ref = w.weather_source_ref()
    assert ref.id == "open-meteo-era5" and "CC BY 4.0" in ref.license and ref.url.startswith("https://open-meteo.com")
    assert ref.nostradamus_component is None
    df = w.get_daily(51.812, 11.707, "2019-01-01", "2019-01-10")
    ref2 = w.weather_source_ref(df)
    assert ref2.retrieved_at is not None and ref2.retrieved_at.tzinfo is not None
    assert ref2.freshness_hours is not None and ref2.freshness_hours > 24 * 365  # newest obs is in 2019


def test_parse_payload_handles_nulls():
    payload = _fake_payload(config.OPEN_METEO_ARCHIVE_URL, {"start_date": "2020-01-01", "end_date": "2020-01-02"})
    payload["daily"]["precipitation_sum"][1] = None
    payload["hourly"]["relative_humidity_2m"] = [None] * 48
    daily, hourly = w._parse_payload(payload)
    assert np.isnan(daily["precip"].iloc[1]) and daily["precip"].iloc[0] == 0.5
    assert daily["leaf_wet_hours"].isna().all()   # RH unknown and no rain in most hours -> not evaluable
    assert hourly["rh"].isna().all() and hourly.index.name == "time"


def test_invalid_range_raises():
    with pytest.raises(ValueError):
        w.get_daily(51.8, 11.7, "2020-01-10", "2020-01-01")


# ================================================================================ live API (optional)
@pytest.mark.network
def test_live_archive_matches_fixture(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(config, "OFFLINE", False)
    site = SITE["dlg"]
    live = w.get_daily(site.lat, site.lon, "2018-06-18", "2018-06-22", fill_recent=False)
    ref = _read(DAILY_FIXTURES["dlg"]).loc["2018-06-18":"2018-06-22"]
    assert live.attrs["origins"] == {"network": [2018]}
    np.testing.assert_allclose(live["precip"].to_numpy(), ref["precip"].to_numpy(), atol=0.051)
    np.testing.assert_allclose(live["tmean"].to_numpy(), ref["tmean"].to_numpy(), atol=0.051)


@pytest.mark.network
def test_live_forecast(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(config, "OFFLINE", False)
    site = SITE["dlg"]
    fd = w.get_forecast_daily(site.lat, site.lon, days=7)
    assert len(fd) == 7 and fd["precip"].notna().all() and fd["et0"].notna().all()
    fh = w.get_forecast_hourly(site.lat, site.lon, days=2)
    assert len(fh) == 48 and set(fh["leaf_wet"].dropna().unique()) <= {0.0, 1.0}


# ================================================================================ HTTP layer (mocked)
class _Resp:
    def __init__(self, status: int, payload: dict | None = None, text: str = ""):
        self.status_code, self._payload, self.text = status, payload, text or json.dumps(payload or {})

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


@pytest.fixture()
def fake_http(monkeypatch):
    responses: list = []
    seen: list = []

    def fake_get(url, params=None, timeout=None, headers=None):
        seen.append((url, params, headers))
        r = responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(config, "OFFLINE", False)
    monkeypatch.setattr(w.requests, "get", fake_get)
    monkeypatch.setattr(w.time, "sleep", lambda s: None)
    w._CALL_LOG.clear()
    return responses, seen


def test_http_success_and_user_agent(fake_http):
    responses, seen = fake_http
    responses.append(_Resp(200, {"daily": {}}))
    assert w._http_get_json("https://example.invalid/x", {"a": 1}) == {"daily": {}}
    assert seen[0][2]["User-Agent"].startswith("AgroDuet")


def test_http_errors(fake_http):
    responses, _ = fake_http
    responses.append(_Resp(429, {"error": True, "reason": "limit"}))
    with pytest.raises(w.RateLimitError):
        w._http_get_json("u", {})
    responses.append(_Resp(400, {"error": True, "reason": "Parameter 'end_date' is out of allowed range"}))
    with pytest.raises(w.OpenMeteoError, match="out of allowed range"):
        w._http_get_json("u", {})
    responses.extend([_Resp(503, None, "busy"), _Resp(200, {"ok": 1})])     # retried once
    assert w._http_get_json("u", {}) == {"ok": 1}
    responses.extend([w.requests.ConnectionError("down")] * 3)
    with pytest.raises(w.OpenMeteoError, match="unreachable"):
        w._http_get_json("u", {})


def test_http_refuses_when_offline(monkeypatch):
    monkeypatch.setattr(config, "OFFLINE", True)
    with pytest.raises(w.OfflineError):
        w._http_get_json("u", {})


def test_throttle_waits_when_budget_is_used(monkeypatch):
    clock = {"t": 1000.0}
    slept: list[float] = []
    monkeypatch.setattr(w.time, "monotonic", lambda: clock["t"])

    def fake_sleep(s):
        slept.append(s)
        clock["t"] += s

    monkeypatch.setattr(w.time, "sleep", fake_sleep)
    monkeypatch.setattr(w, "CALLS_PER_MINUTE", 100.0)
    w._CALL_LOG.clear()
    w._throttle(60.0)
    w._throttle(30.0)
    assert slept == []
    w._throttle(39.0)              # 129 > 100 within 60 s -> must wait for the first entry to expire
    assert len(slept) == 1 and 59.0 < slept[0] < 61.0
    w._CALL_LOG.clear()
