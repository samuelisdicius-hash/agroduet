# SPDX-License-Identifier: Apache-2.0
"""Tests for agroduet.drought (SPI, indicators, FAO-56 water balance, EDO CDI logic, drought status).

All tests run offline on the ERA5 fixtures in tests/fixtures/weather_* (Open-Meteo, 1991-2025) or on
synthetic data with known properties.
"""
from __future__ import annotations

import math
from datetime import date

import numpy as np
import pandas as pd
import pytest
from scipy import stats

from agroduet import config
from agroduet.drought.indicators import (
    DROUGHT_CLASSES,
    assess_drought,
    classify_cdi,
    crop_parameters,
    detect_climate,
    drought_class_from_m1,
    drought_status,
    forecast_outlook,
    indicator_series,
    kc_series,
    ndvi_anomaly_z,
    ndvi_climatology,
    root_zone_soil_moisture,
    season_sowing_date,
    soil_moisture_percentile,
    water_balance,
)
from agroduet.drought.spi import ZERO_THRESHOLD_MM, fit_gamma_mle, rolling_precip, spi, spi_parameters
from agroduet.models import DroughtStatus

FIX = config.FIXTURE_DIR


@pytest.fixture(scope="module")
def dlg() -> pd.DataFrame:
    return pd.read_csv(FIX / "weather_daily_dlg.csv", index_col=0, parse_dates=True)


@pytest.fixture(scope="module")
def ach() -> pd.DataFrame:
    return pd.read_csv(FIX / "weather_daily_ach.csv", index_col=0, parse_dates=True)


def _synthetic_daily(start="1991-01-01", end="2020-12-31", seed=1, summer_dry=False) -> pd.Series:
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, end, freq="D", name="date")
    wet_prob = np.where(idx.month.isin([6, 7, 8]), 0.02, 0.3) if summer_dry else np.full(len(idx), 0.3)
    events = rng.random(len(idx)) < wet_prob
    amounts = rng.gamma(1.5, 6.0, len(idx))
    return pd.Series(np.where(events, np.round(amounts, 1), 0.0), index=idx, name="precip")


# ================================================================================================ SPI
@pytest.mark.parametrize("scale", [30, 90])
def test_spi_is_standard_normal_over_calibration(dlg, scale):
    s = spi(dlg["precip"], scale)
    cal = s.loc["1991":"2020"].dropna()
    assert len(cal) > 10_000
    assert abs(cal.mean()) < 0.05
    assert abs(cal.std() - 1.0) < 0.05
    for month in range(1, 13):  # each month has its own fit
        m = cal[cal.index.month == month]
        assert abs(m.mean()) < 0.1 and abs(m.std() - 1.0) < 0.15


def test_spi_monotonic_in_accumulated_precipitation(dlg):
    acc = rolling_precip(dlg["precip"], 90)
    df = pd.DataFrame({"acc": acc, "spi": spi(dlg["precip"], 90)}).dropna()
    for month in range(1, 13):
        sub = df[df.index.month == month].sort_values("acc")
        assert (np.diff(sub["spi"].to_numpy()) >= -1e-9).all()


def test_spi_increases_when_rain_is_added_outside_calibration(dlg):
    base = spi(dlg["precip"], 30)
    wetter = dlg["precip"].copy()
    wetter.loc["2023-06-10"] += 20.0
    s2 = spi(wetter, 30)
    affected = (s2.index >= "2023-06-10") & (s2.index <= "2023-07-09")
    assert (s2[affected] > base[affected]).all()
    np.testing.assert_allclose(s2[~affected].dropna(), base[~affected].dropna())  # calibration unchanged


def test_spi_missing_day_invalidates_windows(dlg):
    p = dlg["precip"].loc["1991":"2021"].copy()
    p.loc["2021-03-01"] = np.nan
    s = spi(p, 30)
    assert s.loc["2021-03-01":"2021-03-30"].isna().all()
    assert np.isfinite(s.loc["2021-03-31"])


def test_gamma_mle_matches_scipy_and_true_parameters():
    rng = np.random.default_rng(42)
    x = rng.gamma(shape=3.0, scale=20.0, size=5000)
    a, b = fit_gamma_mle(x)
    a_ref, _, b_ref = stats.gamma.fit(x, floc=0)
    assert a == pytest.approx(a_ref, rel=1e-5)
    assert b == pytest.approx(b_ref, rel=1e-5)
    assert abs(a - 3.0) / 3.0 < 0.05


def test_spi_zero_precipitation_uses_centre_of_probability_mass():
    p = _synthetic_daily(summer_dry=True)
    params = spi_parameters(p, 30)
    jul = params.loc[7]
    assert jul["n_zero"] > 0.3 * jul["n"]  # many dry 30-day windows in the synthetic summer
    assert jul["p0"] == pytest.approx(jul["n_zero"] / (jul["n"] + 1))
    s = spi(p, 30)
    acc = rolling_precip(p, 30)
    zero_days = acc.index[(acc < ZERO_THRESHOLD_MM) & (acc.index.month == 7)]
    expected = stats.norm.ppf((jul["n_zero"] + 1) / (2 * (jul["n"] + 1)))
    np.testing.assert_allclose(s.loc[zero_days], expected)
    # centre-of-mass scoring has a smaller mean bias than the classic McKee score Phi^-1(p0)
    july = s[s.index.month == 7].dropna()
    classic = july.where(~july.index.isin(zero_days), stats.norm.ppf(jul["p0"]))
    assert abs(july.mean()) < abs(classic.mean())


def test_spi_undefined_without_rain():
    p = _synthetic_daily()
    p[p.index.month.isin([7, 8])] = 0.0  # no rain at all in Jul/Aug -> no gamma fit for August windows
    s = spi(p, 30)
    assert s[s.index.month == 8].isna().all()
    assert s[s.index.month == 4].notna().any()


# ================================================================================ soil moisture
def test_root_zone_soil_moisture_is_depth_weighted():
    idx = pd.date_range("2020-01-01", periods=3, freq="D")
    d = pd.DataFrame({"sm_0_7": [0.1, 0.1, np.nan], "sm_7_28": [0.2, 0.2, 0.2], "sm_28_100": [0.3, 0.3, 0.3]}, index=idx)
    rz = root_zone_soil_moisture(d)
    assert rz.iloc[0] == pytest.approx((7 * 0.1 + 21 * 0.2 + 72 * 0.3) / 100)
    assert np.isnan(rz.iloc[2])


def test_soil_moisture_percentile_bounds_and_uniformity(dlg):
    pct = soil_moisture_percentile(root_zone_soil_moisture(dlg))
    valid = pct.dropna()
    assert len(valid) == len(dlg)
    assert valid.between(0.0, 100.0).all()
    cal = pct.loc["1991":"2020"]
    assert abs(cal.mean() - 50.0) < 1.0
    assert abs((cal < 15.87).mean() - 0.1587) < 0.02  # ~uniform -> z<-1 share like a normal score


def test_soil_moisture_percentile_monotonic_and_extremes():
    idx = pd.date_range("1991-01-01", "2020-12-31", freq="D")
    rng = np.random.default_rng(3)
    sm = pd.Series(0.3 + 0.05 * np.sin(2 * np.pi * idx.day_of_year / 365) + rng.normal(0, 0.01, len(idx)), index=idx)
    extra = pd.Series([0.0, 0.25, 0.29, 0.31, 1.0], index=pd.DatetimeIndex(["2021-06-15"] * 1 + ["2022-06-15", "2023-06-15", "2024-06-15", "2025-06-15"]))
    pct = soil_moisture_percentile(pd.concat([sm, extra]))
    assert pct.loc["2021-06-15"] == 0.0
    assert pct.loc["2025-06-15"] == 100.0
    assert pct.loc["2022-06-15"] < pct.loc["2023-06-15"] < pct.loc["2024-06-15"]


def test_soil_moisture_percentile_needs_climatology():
    idx = pd.date_range("2018-01-01", "2019-12-31", freq="D")
    pct = soil_moisture_percentile(pd.Series(0.3, index=idx))
    assert pct.isna().all()


# ================================================================================ NDVI anomaly
def _synthetic_ndvi(seed=0) -> pd.Series:
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2016-01-01", "2021-12-31", freq="5D")
    base = 0.45 + 0.3 * np.sin(2 * np.pi * (idx.day_of_year - 80) / 365)
    return pd.Series(base + rng.normal(0, 0.02, len(idx)), index=idx)


def test_ndvi_anomaly_detects_planted_anomaly():
    nd = _synthetic_ndvi()
    hit = (nd.index >= "2018-06-01") & (nd.index <= "2018-06-30")
    nd[hit] -= 0.2
    z = ndvi_anomaly_z(nd)
    assert (z[hit] < -2.0).all()
    normal = z[(nd.index.year == 2020)].dropna()
    assert (normal.abs() < 3.5).all()


def test_ndvi_anomaly_with_given_climatology():
    nd = pd.Series([0.6, 0.4, 0.5], index=pd.to_datetime(["2022-05-01", "2022-05-02", "2022-05-03"]))
    clim = pd.DataFrame({"mean": 0.5, "std": 0.1, "n_years": 5}, index=pd.RangeIndex(1, 366, name="doy"))
    np.testing.assert_allclose(ndvi_anomaly_z(nd, clim).to_numpy(), [1.0, -1.0, 0.0])
    tiny = clim.assign(std=0.001)  # std floor (0.05) guards against tiny reference spread
    np.testing.assert_allclose(ndvi_anomaly_z(nd, tiny).to_numpy(), [2.0, -2.0, 0.0])
    built = ndvi_climatology(_synthetic_ndvi())
    assert built["mean"].notna().all() and (built["n_years"] >= 5).all()


def test_ndvi_anomaly_on_sentinel2_fixture_is_bounded():
    path = FIX / "eo_ndvi_dlg-ww-01.csv"
    if not path.exists():
        pytest.skip("B3 NDVI fixture not present")
    nd = pd.read_csv(path, index_col=0, parse_dates=True)
    z = ndvi_anomaly_z(nd).dropna()
    assert len(z) > 10
    assert z.abs().max() < 20  # std floor keeps anomalies finite and moderate


# ================================================================================ FAO-56 water balance
def test_kc_curve_follows_fao56_values():
    cp = crop_parameters("winter_wheat", "temperate")
    assert (cp.kc_ini, cp.kc_mid, cp.kc_end) == (0.4, 1.15, 0.25)
    assert cp.season_days == 295
    sow = date(2017, 10, 8)
    idx = pd.date_range(sow, periods=cp.season_days + 10, freq="D")
    kc = kc_series("winter_wheat", sow, idx, "temperate")
    l1, l2, l3, l4 = cp.stage_days
    assert kc["kc"].iloc[0] == 0.4 and kc["stage"].iloc[0] == "init"
    assert kc["kc"].iloc[l1 + l2 + 1] == 1.15 and kc["stage"].iloc[l1 + l2 + 1] == "mid"
    assert kc["kc"].iloc[-1] == 0.25 and kc["stage"].iloc[-1] == "post"
    dev = kc["kc"].iloc[l1:l1 + l2].to_numpy()
    assert (np.diff(dev) > 0).all()
    assert crop_parameters("winter_barley", "mediterranean").season_days == 160
    with pytest.raises(ValueError):
        crop_parameters("rice")


def test_water_balance_conserves_mass_on_2018_season(dlg):
    wb = water_balance(dlg, 250.0, "winter_wheat", date(2017, 10, 8), end=date(2018, 7, 31))
    assert list(wb.columns[:4]) == ["depletion_mm", "taw_mm", "raw_mm", "ks"]
    balance = wb["precip_mm"].sum() + wb["irrigation_mm"].sum() - wb["eta_mm"].sum() - wb["dp_mm"].sum()
    assert balance == pytest.approx(0.0 - wb["depletion_mm"].iloc[-1], abs=1e-6)  # = Dr0 - Dr_end
    assert wb["depletion_mm"].between(0, 250).all()
    assert wb["ks"].between(0, 1).all()
    assert (wb.loc[wb["depletion_mm"] <= wb["raw_mm"], "ks"] == 1.0).all()
    assert wb["raw_mm"].iloc[0] == pytest.approx(0.55 * 250)
    assert wb["eta_mm"].le(wb["etc_mm"] + 1e-12).all()


def test_water_balance_dry_spell_then_refill():
    idx = pd.date_range("2020-04-01", periods=90, freq="D")
    precip = np.zeros(90)
    precip[80] = 300.0
    daily = pd.DataFrame({"precip": precip, "et0": 5.0, "tmean": 15.0}, index=idx)
    wb = water_balance(daily, 100.0, "spring_barley", date(2020, 4, 1), initial_depletion_mm=10.0)
    dr = wb["depletion_mm"].to_numpy()
    assert (np.diff(dr[:80]) >= 0).all() and dr[79] > 55.0          # depletion grows beyond RAW
    assert wb["ks"].iloc[79] < 1.0                                   # water stress reduces ET
    assert dr[80] == 0.0 and wb["dp_mm"].iloc[80] > 0                # refill to FC + drainage
    balance = wb["precip_mm"].sum() - wb["eta_mm"].sum() - wb["dp_mm"].sum()
    assert balance == pytest.approx(10.0 - dr[-1], abs=1e-9)


def test_water_balance_irrigation_and_gaps():
    idx = pd.date_range("2020-05-01", periods=30, freq="D")
    daily = pd.DataFrame({"precip": 0.0, "et0": 4.0}, index=idx)
    daily.loc[idx[10], "et0"] = np.nan
    no_irr = water_balance(daily, 150.0, "grain_maize", date(2020, 5, 1))
    irr = water_balance(daily, 150.0, "grain_maize", date(2020, 5, 1), irrigation_mm=pd.Series([20.0], index=[idx[20]]))
    assert irr["depletion_mm"].iloc[-1] < no_irr["depletion_mm"].iloc[-1]
    assert bool(no_irr["data_gap"].iloc[10]) and no_irr["depletion_mm"].iloc[10] == no_irr["depletion_mm"].iloc[9]
    with pytest.raises(ValueError):
        water_balance(daily, 0.0, "grain_maize", date(2020, 5, 1))


def test_detect_climate(dlg, ach):
    assert detect_climate(dlg) == "temperate"
    assert detect_climate(ach) == "mediterranean"


# ================================================================================ CDI decision table
CDI_CASES = [
    # spi_3, spi_1, sm_pct, ndvi_z, prev, expected            (EDO CDI v4.1.1 factsheet, Table 2a column)
    (0.0, 0.0, 50, None, None, "normal"),                     # A
    (-1.2, 0.0, 50, None, None, "watch"),                     # B: SPI-3 < -1
    (0.0, -2.1, 50, None, None, "watch"),                     # B: SPI-1 < -2
    (-0.9, -1.9, 50, None, None, "normal"),                   # just above both thresholds
    (-1.2, 0.0, 10, None, None, "warning"),                   # F
    (0.0, 0.0, 10, None, None, "warning"),                    # C, not wet
    (0.5, 0.8, 10, None, None, "normal"),                     # C, wet (SPI-1 > 0.5 and SPI-3 > 0)
    (-1.2, 0.0, 50, -1.2, None, "alert"),                     # G
    (-1.2, 0.0, 10, -1.5, None, "alert"),                     # H
    (0.0, 0.0, 10, -1.5, None, "alert"),                      # E
    (0.0, 0.0, 50, -1.5, None, "normal"),                     # D from no drought
    (0.0, 0.0, 50, -1.5, "watch", "alert"),                   # D during a drought
    (0.0, 1.5, 50, -1.5, "watch", "recovery"),                # v4.1: veg. anomaly ignored if SPI-1 > 1
    (0.0, 0.0, 25, None, "warning", "warning"),               # A row 4: z_SM <= -0.5 keeps WARNING
    (0.0, 0.0, 40, None, "warning", "partial_recovery"),      # A row 4: (-0.5, 0] temporary SM recovery
    (0.0, 0.0, 70, None, "warning", "recovery"),              # A row 4: > 0
    (-1.2, 0.0, 70, None, "warning", "watch"),                # B row 4: > 0
    (-1.2, 0.0, 25, None, "warning", "warning"),              # B row 4
    (0.0, 0.0, 50, -0.7, "alert", "alert"),                   # A row 6: z_veg <= -0.5 keeps ALERT
    (0.0, 0.0, 50, -0.2, "alert", "partial_recovery"),        # A row 6: temporary vegetation recovery
    (0.0, 0.0, 50, 0.3, "alert", "recovery"),                 # A row 6: > 0
    (0.0, 0.0, 50, None, "alert", "recovery"),                # veg. masked (Table 2b row 6, col A)
    (-1.2, 0.0, 50, None, "alert", "watch"),                  # Table 2b row 6, col B
    (0.0, 0.0, 10, 0.3, "alert", "warning"),                  # C row 6: > 0
    (0.0, 0.0, 10, -0.7, "alert", "alert"),                   # C row 6
    (-1.2, 0.0, 10, -0.2, "alert", "partial_recovery"),       # F row 6
    (0.0, 0.0, 50, None, "partial_recovery", "recovery"),     # A rows 5/7
    (-1.2, 0.0, 50, None, "partial_recovery", "watch"),       # B rows 5/7
    (0.0, 0.0, 10, None, "partial_recovery", "warning"),      # C rows 5/7
    (0.0, 0.0, 50, None, "watch", "recovery"),                # A row 3
    (0.0, 0.0, 50, None, "recovery", "normal"),               # A row 2
    (0.6, 0.6, 10, None, "recovery", "normal"),               # C row 2, wet
    (0.6, 0.6, 10, None, "watch", "warning"),                 # C row 3, wet but ongoing
    (None, None, None, None, None, "normal"),                 # nothing known
    (None, None, None, None, "warning", "recovery"),          # all masked (Table 2c, col A)
    (float("nan"), None, float("nan"), None, "alert", "recovery"),
]


@pytest.mark.parametrize("spi_3,spi_1,sm_pct,ndvi_z,prev,expected", CDI_CASES)
def test_classify_cdi_decision_table(spi_3, spi_1, sm_pct, ndvi_z, prev, expected):
    assert classify_cdi(spi_3, spi_1, sm_pct, ndvi_z, prev) == expected


def test_classify_cdi_properties():
    rng = np.random.default_rng(7)
    for _ in range(2000):
        args = (rng.normal(-0.5, 1.2), rng.normal(-0.5, 1.5), rng.uniform(0, 100),
                None if rng.random() < 0.3 else rng.normal(-0.3, 1.2))
        prev = DROUGHT_CLASSES[rng.integers(len(DROUGHT_CLASSES))]
        out = classify_cdi(*args, prev)
        assert out in DROUGHT_CLASSES
        # rows 1 and 2 (no drought / recovery) behave identically and never yield recovery classes
        assert classify_cdi(*args, "normal") == classify_cdi(*args, "recovery")
        assert classify_cdi(*args, "normal") in ("normal", "watch", "warning", "alert")
    with pytest.raises(ValueError):
        classify_cdi(0, 0, 50, None, "severe")


def test_m1_class_mapping():
    assert [drought_class_from_m1(i) for i in range(7)] == [
        "normal", "watch", "warning", "alert", "recovery", "partial_recovery", "partial_recovery"]
    assert drought_class_from_m1("Temporary Soil Moisture Recovery") == "partial_recovery"
    assert drought_class_from_m1("WARNING") == "warning"
    assert drought_class_from_m1(3.0) == "alert"
    for bad in ("drought", 9, True):
        with pytest.raises(ValueError):
            drought_class_from_m1(bad)


# ================================================================================ drought status
def test_season_sowing_date():
    assert season_sowing_date(date(2025, 10, 8), date(2018, 6, 20)) == date(2017, 10, 8)
    assert season_sowing_date(date(2025, 10, 8), date(2018, 10, 8)) == date(2018, 10, 8)
    assert season_sowing_date(date(2024, 2, 29), date(2023, 3, 1)) == date(2023, 2, 28)


def test_drought_status_2018_dlg_is_not_normal(dlg):
    """2018 drought in central Germany: verified in the ERA5 data (SPI-3 and soil moisture), not assumed."""
    a = assess_drought(config.FIELDS["dlg-ww-01"], date(2018, 6, 20), dlg)
    st = a.status
    assert isinstance(st, DroughtStatus)
    assert st.cdi_class != "normal"
    assert st.cdi_class in ("watch", "warning", "alert")
    assert st.spi_3 < -1.0 and st.soil_moisture_percentile < 15.87   # why: P deficit + soil-moisture deficit
    assert st.water_deficit_mm > 0.55 * 250                            # depletion beyond RAW (Ks < 1)
    assert st.source == "agroduet-indicators"
    keys = [d.key for d in st.drivers]
    assert keys[:3] == ["driver.spi_3", "driver.spi_1", "driver.soil_moisture_percentile"]
    assert "driver.water_deficit" in keys
    assert len(a.cdi_trace) == 37 and a.cdi_trace[-1] == ("2018-06-20", st.cdi_class)
    assert "limitation.ndvi_unavailable" in a.limitations and "limitation.no_forecast" in a.limitations


def test_drought_status_uses_no_future_data(dlg):
    on = date(2023, 6, 20)  # after the calibration period: truncation must not change anything
    full = drought_status(config.FIELDS["dlg-ww-01"], on, dlg)
    cut = drought_status(config.FIELDS["dlg-ww-01"], on, dlg.loc[:"2023-06-20"])
    assert full == cut


def test_drought_status_m1_class_overrides(dlg):
    st = drought_status(config.FIELDS["dlg-ww-01"], date(2018, 6, 20), dlg, m1_cdi_class=3)
    assert st.cdi_class == "alert" and st.source == "nostradamus-m1"
    assert any(d.key == "driver.spi_3" for d in st.drivers)


def test_drought_status_alert_with_vegetation_anomaly(dlg):
    nd = _synthetic_ndvi()
    nd = nd[(nd.index.year >= 2016) & (nd.index.year <= 2021)]
    hit = (nd.index >= "2018-06-01") & (nd.index <= "2018-06-20")
    nd[hit] -= 0.25
    a = assess_drought(config.FIELDS["dlg-ww-01"], date(2018, 6, 20), dlg, ndvi=nd)
    assert a.status.ndvi_anomaly_z is not None and a.status.ndvi_anomaly_z < -1
    assert a.status.cdi_class == "alert"
    assert "limitation.ndvi_short_record" in a.limitations


def test_drought_status_outlook_from_forecast(dlg):
    field = config.FIELDS["dlg-ww-01"]
    on = date(2023, 6, 20)
    idx = pd.date_range(on, periods=7, freq="D", name="date")
    wet = pd.DataFrame({"precip": 15.0, "et0": 1.5}, index=idx)
    dry = pd.DataFrame({"precip": 0.0, "et0": 7.0}, index=idx)
    clim = dlg.loc["1991":"2020"]
    doy_mean = clim.groupby([clim.index.month, clim.index.day])[["precip", "et0"]].mean()
    typical = pd.DataFrame([doy_mean.loc[(d.month, d.day)].to_dict() for d in idx], index=idx)
    assert drought_status(field, on, dlg, forecast_daily=wet).outlook_7d == "improving"
    assert drought_status(field, on, dlg, forecast_daily=dry).outlook_7d == "worsening"
    assert drought_status(field, on, dlg, forecast_daily=typical).outlook_7d == "stable"
    out = forecast_outlook(dlg, dry, on)
    assert out is not None and out[1]["method"] == "standardised" and out[1]["z"] < -0.5
    st = drought_status(field, on, dlg, forecast_daily=dry)
    assert any(d.key == "driver.forecast_balance" and d.value == pytest.approx(-49.0) for d in st.drivers)


def test_drought_status_degrades_with_short_history(dlg):
    short = dlg.loc["2017-01-01":"2018-06-20"]
    a = assess_drought(config.FIELDS["dlg-ww-01"], date(2018, 6, 20), short)
    assert a.status.spi_3 is None and a.status.spi_1 is None
    assert a.status.soil_moisture_percentile is None
    assert a.status.water_deficit_mm is not None          # the bucket model needs no climatology
    assert {"limitation.short_climatology", "limitation.spi_unavailable",
            "limitation.soil_moisture_unavailable"} <= set(a.limitations)


def test_drought_status_handles_archive_latency(dlg):
    lagged = dlg.loc[:"2023-06-20"].copy()
    lagged.loc["2023-06-15":, ["precip", "sm_0_7", "sm_7_28", "sm_28_100"]] = np.nan
    a = assess_drought(config.FIELDS["dlg-ww-01"], date(2023, 6, 20), lagged)
    assert a.status.spi_3 is not None and a.details["data_dates"]["spi_3"] == "2023-06-14"
    assert "limitation.data_lag" in a.limitations


def test_drought_status_acheleia_winter_barley(ach):
    a = assess_drought(config.FIELDS["ach-wb-01"], date(2025, 3, 15), ach)
    st = a.status
    assert st.cdi_class in DROUGHT_CLASSES
    assert st.spi_3 is not None and math.isfinite(st.spi_3)
    assert a.details["climate"] == "mediterranean" and a.details["season_sowing"] == "2024-11-20"
    assert st.water_deficit_mm is not None and 0 <= st.water_deficit_mm <= 150


def test_drought_status_accepts_b3_ndvi_frame(dlg):
    path = FIX / "eo_ndvi_dlg-ww-01.csv"
    if not path.exists():
        pytest.skip("B3 NDVI fixture not present")
    nd = pd.read_csv(path, index_col=0, parse_dates=True)
    a = assess_drought(config.FIELDS["dlg-ww-01"], date(2022, 6, 20), dlg, ndvi=nd)
    assert a.status.cdi_class in DROUGHT_CLASSES
    assert a.details.get("ndvi_years") == 5


def test_indicator_series_matches_drought_status(dlg):
    ind = indicator_series(dlg)
    assert list(ind.columns) == ["spi_1", "spi_3", "soil_moisture_percentile", "sm_root_0_100"]
    st = drought_status(config.FIELDS["dlg-ww-01"], date(2018, 6, 20), dlg)
    row = ind.loc["2018-06-20"]
    assert round(row["spi_3"], 2) == st.spi_3 and round(row["spi_1"], 2) == st.spi_1
    assert round(row["soil_moisture_percentile"], 1) == st.soil_moisture_percentile


def test_drought_status_without_et0_skips_water_balance(dlg):
    a = assess_drought(config.FIELDS["dlg-ww-01"], date(2018, 6, 20), dlg.drop(columns=["et0"]))
    assert a.status.water_deficit_mm is None and "limitation.no_et0" in a.limitations
    no_fc = config.FIELDS["dlg-ww-01"].model_copy(update={"soil_field_capacity_mm": None})
    b = assess_drought(no_fc, date(2018, 6, 20), dlg)
    assert b.status.water_deficit_mm is None and "limitation.no_soil_capacity" in b.limitations
