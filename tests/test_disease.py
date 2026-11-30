# SPDX-License-Identifier: Apache-2.0
"""Tests for agroduet.disease.rules and agroduet.disease.m4_adapter (offline)."""
from __future__ import annotations

import json
from datetime import date

import numpy as np
import pandas as pd
import pytest
import rasterio

from agroduet import config
from agroduet.disease import m4_adapter as m4
from agroduet.disease import phenology as ph
from agroduet.disease import rules
from agroduet.models import DiseaseRisk

FIX = config.FIXTURE_DIR


# --------------------------------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------------------------------
def _hourly(start: str, hours: int, temp=12.0, rh=55.0, precip=0.0) -> pd.DataFrame:
    idx = pd.date_range(start, periods=hours, freq="h", name="time")

    def arr(v):
        return np.full(hours, float(v)) if np.isscalar(v) else np.asarray(v, dtype=float)

    t, r, p = arr(temp), arr(rh), arr(precip)
    df = pd.DataFrame({"temp": t, "rh": r, "precip": p, "dewpoint": t - 2.0, "wind": 2.0}, index=idx)
    df["leaf_wet"] = ((df["rh"] >= 90) | (df["precip"] >= 0.1)).astype(int)
    return df


def _set(df: pd.DataFrame, start: str, end: str, **cols) -> pd.DataFrame:
    df = df.copy()
    for k, v in cols.items():
        df.loc[start:end, k] = v
    df["leaf_wet"] = ((df["rh"] >= 90) | (df["precip"] >= 0.1)).astype(int)
    return df


def _zadoks(h: pd.DataFrame, code: int) -> pd.Series:
    days = pd.date_range(h.index.min().normalize(), h.index.max().normalize(), freq="D")
    return pd.Series(code, index=days, name="zadoks")


def _events(res: dict, disease: str) -> list[str]:
    df = res[disease]
    return [d.strftime("%Y-%m-%d") for d in df.index[df["infection_event"]]]


def _fixture(season: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    h = pd.read_csv(FIX / f"disease_dlg_hourly_{season}.csv", index_col="time", parse_dates=True)
    d = pd.read_csv(FIX / f"disease_dlg_daily_{season}.csv", index_col="date", parse_dates=True)
    return h, d


# --------------------------------------------------------------------------------------------------
# hourly preparation and flags
# --------------------------------------------------------------------------------------------------
def test_prepare_hourly_reindexes_and_derives_leaf_wet():
    h = _hourly("2024-05-01", 30, rh=95.0).drop(columns=["leaf_wet"])
    h = pd.concat([h, h.iloc[[3]]])                     # duplicate hour
    h = h.drop(h.index[10])                              # missing hour
    p = rules.prepare_hourly(h)
    assert len(p) == 48 and p.index.is_monotonic_increasing and not p.index.duplicated().any()
    assert p["leaf_wet"].iloc[0] == 1
    assert not p["valid"].iloc[10] and not p["valid"].iloc[40]


def test_hourly_infection_conditions_columns_and_values():
    h, _ = _fixture("2023_2024")
    flags = rules.hourly_infection_conditions(h.loc["2024-05-01":"2024-05-31"])
    assert set(flags.columns) == set(rules.RULES)
    assert set(np.unique(flags.to_numpy())) <= {0, 1}
    assert len(flags) == 31 * 24


def test_diseases_by_crop_contract():
    assert rules.DISEASES_BY_CROP["winter_wheat"] == [
        "septoria_tritici", "yellow_rust", "brown_rust", "powdery_mildew", "fusarium_head_blight"]
    assert rules.DISEASES_BY_CROP["winter_barley"] == ["net_blotch", "yellow_rust", "brown_rust", "powdery_mildew"]
    for diseases in rules.DISEASES_BY_CROP.values():
        assert set(diseases) <= set(rules.RULES)


# --------------------------------------------------------------------------------------------------
# hand-built scenarios
# --------------------------------------------------------------------------------------------------
def test_24h_wet_at_15C_gives_septoria_event():
    h = _hourly("2024-04-01", 30 * 24)                                    # dry background
    h = _set(h, "2024-04-21 00:00", "2024-04-21 23:00", temp=15.0, rh=98.0)
    h = _set(h, "2024-04-21 06:00", "2024-04-21 11:00", precip=0.5)      # 3 mm rain-splash
    res = rules.daily_risk_series("winter_wheat", h, None, _zadoks(h, 37))
    assert _events(res, "septoria_tritici") == ["2024-04-21"]
    assert "2024-04-21" in _events(res, "brown_rust")       # 24 h >= 6 h needed at 15 degC
    assert _events(res, "yellow_rust") == []                # 15 degC is outside 5-12 degC
    sep = res["septoria_tritici"]
    assert sep.loc["2024-04-21", "score"] > sep.loc["2024-04-20", "score"]
    assert sep.loc["2024-04-21", "level"] in ("moderate", "high")


def test_wet_day_without_rain_splash_is_no_septoria_event():
    h = _hourly("2024-04-01", 30 * 24)
    h = _set(h, "2024-04-21 00:00", "2024-04-21 23:00", temp=15.0, rh=98.0)   # dew only
    res = rules.daily_risk_series("winter_wheat", h, None, _zadoks(h, 37))
    assert _events(res, "septoria_tritici") == []


def test_cold_rain_below_6_5C_is_no_septoria_event():
    h = _hourly("2024-03-01", 20 * 24, temp=4.0)
    h = _set(h, "2024-03-10 00:00", "2024-03-11 23:00", temp=5.0, rh=99.0, precip=0.3)
    res = rules.daily_risk_series("winter_wheat", h, None, _zadoks(h, 30))
    assert _events(res, "septoria_tritici") == []


def test_hot_dry_week_is_low_risk_everywhere():
    hours = 21 * 24
    diurnal = 29.0 + 4.0 * np.sin(np.arange(hours) * 2 * np.pi / 24)
    h = _hourly("2024-06-01", hours, temp=diurnal, rh=35.0, precip=0.0)
    for code in (37, 63):
        res = rules.daily_risk_series("winter_wheat", h, None, _zadoks(h, code))
        for disease, df in res.items():
            assert not df["infection_event"].any(), disease
            assert (df["score"] < rules.LEVEL_THRESHOLDS[0]).all(), disease
            assert (df["level"] == "low").all(), disease
    res_b = rules.daily_risk_series("winter_barley", h, None, _zadoks(h, 37))
    assert all((df["score"] == 0).all() for df in res_b.values())


def test_fhb_only_around_anthesis():
    h = _hourly("2024-05-20", 21 * 24, temp=14.0, rh=70.0)
    h = _set(h, "2024-06-01 00:00", "2024-06-04 23:00", temp=19.0, rh=97.0)
    h = _set(h, "2024-06-02 00:00", "2024-06-02 12:00", precip=0.3)
    outside = rules.daily_risk_series("winter_wheat", h, None, _zadoks(h, 39))["fusarium_head_blight"]
    late = rules.daily_risk_series("winter_wheat", h, None, _zadoks(h, 83))["fusarium_head_blight"]
    inside = rules.daily_risk_series("winter_wheat", h, None, _zadoks(h, 63))["fusarium_head_blight"]
    assert (outside["score"] == 0).all() and (late["score"] == 0).all()
    assert inside["infection_event"].any()                  # >= 40 h saturated in 72 h at 10-30 degC
    assert inside.loc["2024-06-04", "score"] >= rules.LEVEL_THRESHOLDS[0]
    # the weather signal is the same; only the growth-stage window differs
    assert outside["infection_event"].equals(inside["infection_event"])
    gs_driver = [d for d in json.loads(outside.loc["2024-06-04", "drivers"])
                 if d["key"] == "driver.growth_stage_window"][0]
    assert gs_driver["value"] == 0.0 and gs_driver["weight"] < 0


def test_yellow_rust_needs_cool_dew_of_sufficient_length():
    def nights(dew_hours: int, dew_temp: float) -> pd.DataFrame:
        h = _hourly("2024-04-01", 14 * 24, temp=14.0, rh=60.0)
        for day in pd.date_range("2024-04-05", "2024-04-07"):
            s = day + pd.Timedelta(hours=1)
            h = _set(h, str(s), str(s + pd.Timedelta(hours=dew_hours - 1)), temp=dew_temp, rh=96.0)
        return h

    long_cool = rules.daily_risk_series("winter_wheat", nights(8, 8.0), None, _zadoks(nights(8, 8.0), 32))
    short_cool = rules.daily_risk_series("winter_wheat", nights(3, 8.0), None, _zadoks(nights(3, 8.0), 32))
    long_warm = rules.daily_risk_series("winter_wheat", nights(8, 15.0), None, _zadoks(nights(8, 15.0), 32))
    assert _events(long_cool, "yellow_rust") == ["2024-04-05", "2024-04-06", "2024-04-07"]
    assert _events(short_cool, "yellow_rust") == []
    assert _events(long_warm, "yellow_rust") == []
    assert len(_events(long_warm, "brown_rust")) == 3        # 8 h >= 6 h needed at 15 degC


def test_brown_rust_required_dew_depends_on_temperature():
    def spell(temp: float) -> pd.DataFrame:
        h = _hourly("2024-05-01", 10 * 24, temp=16.0, rh=60.0)
        return _set(h, "2024-05-05 02:00", "2024-05-05 06:00", temp=temp, rh=97.0)   # 5 h
    assert rules.required_hours(rules.RULES["brown_rust"], 20.0) == pytest.approx(4.0)
    assert rules.required_hours(rules.RULES["brown_rust"], 10.0) == pytest.approx(12.0)
    assert rules.required_hours(rules.RULES["brown_rust"], 30.0) == float("inf")
    warm = rules.daily_risk_series("winter_wheat", spell(20.0), None, _zadoks(spell(20.0), 45))
    cool = rules.daily_risk_series("winter_wheat", spell(10.0), None, _zadoks(spell(10.0), 45))
    assert _events(warm, "brown_rust") == ["2024-05-05"]
    assert _events(cool, "brown_rust") == []


def test_net_blotch_spell_length():
    h = _hourly("2024-05-01", 10 * 24, temp=12.0, rh=60.0)
    long_ = _set(h, "2024-05-04 00:00", "2024-05-04 11:00", temp=18.0, rh=95.0)    # 12 h
    short = _set(h, "2024-05-04 00:00", "2024-05-04 07:00", temp=18.0, rh=95.0)    # 8 h
    assert _events(rules.daily_risk_series("winter_barley", long_, None, _zadoks(h, 32)), "net_blotch") == ["2024-05-04"]
    assert _events(rules.daily_risk_series("winter_barley", short, None, _zadoks(h, 32)), "net_blotch") == []


def test_powdery_mildew_humid_but_not_rainy():
    h = _hourly("2024-05-01", 10 * 24, temp=12.0, rh=60.0)
    humid = _set(h, "2024-05-04 08:00", "2024-05-04 15:00", temp=15.0, rh=88.0)    # 8 humid h
    rainy = _set(humid, "2024-05-04 18:00", "2024-05-04 23:00", precip=1.5)       # 9 mm later
    assert _events(rules.daily_risk_series("winter_wheat", humid, None, _zadoks(h, 32)), "powdery_mildew") == ["2024-05-04"]
    assert _events(rules.daily_risk_series("winter_wheat", rainy, None, _zadoks(h, 32)), "powdery_mildew") == []


def test_score_decays_after_event_and_drivers_sum_to_score():
    h = _hourly("2024-04-01", 40 * 24)
    h = _set(h, "2024-04-10 00:00", "2024-04-10 23:00", temp=15.0, rh=98.0)
    h = _set(h, "2024-04-10 06:00", "2024-04-10 11:00", precip=0.5)
    res = rules.daily_risk_series("winter_wheat", h, None, _zadoks(h, 37))
    sep = res["septoria_tritici"]["score"].loc["2024-04-10":"2024-05-05"]
    assert (sep.diff().dropna() <= 1e-9).all()               # non-increasing without new events
    assert sep.iloc[-1] < sep.iloc[0] / 2
    for disease, df in res.items():
        for d, row in df.iterrows():
            items = json.loads(row["drivers"])
            assert sum(i["weight"] for i in items) == pytest.approx(row["score"], abs=2e-3), (disease, d)
            assert 0.0 <= row["score"] <= 1.0
            assert row["level"] == rules.level_for(row["score"]) or abs(row["score"] - 0.35) < 1e-3 \
                or abs(row["score"] - 0.65) < 1e-3
            assert {i["key"] for i in items} <= set(rules.DRIVER_KEYS)


def test_growth_stage_factor_unknown_stage_is_zero():
    h = _hourly("2024-04-01", 5 * 24)
    z = pd.Series([np.nan] * 5, index=pd.date_range("2024-04-01", periods=5, freq="D"))
    res = rules.daily_risk_series("winter_wheat", h, None, z)
    assert all((df["gs_factor"] == 0).all() for df in res.values())


# --------------------------------------------------------------------------------------------------
# real DLG seasons
# --------------------------------------------------------------------------------------------------
def _season_scores(season: str, disease: str, start: str, end: str) -> pd.Series:
    h, d = _fixture(season)
    field = config.FIELDS["dlg-ww-01"]
    year = int(season[-4:])
    z = ph.growth_stage_series("winter_wheat", ph.season_sowing_date(field, date(year, 6, 1)), d)
    return rules.daily_risk_series("winter_wheat", h, d, z)[disease]["score"].loc[start:end]


def test_wet_2024_spring_has_higher_septoria_risk_than_drought_2018():
    """2018 was a drought spring in central Germany, May-June 2024 was wet (fixture precipitation:
    see assertion) - the rule score must reflect this ordering."""
    h18, _ = _fixture("2017_2018")
    h24, _ = _fixture("2023_2024")
    assert h24.loc["2024-04-15":"2024-06-15", "precip"].sum() > h18.loc["2018-04-15":"2018-06-15", "precip"].sum()
    s18 = _season_scores("2017_2018", "septoria_tritici", "2018-04-15", "2018-06-15")
    s24 = _season_scores("2023_2024", "septoria_tritici", "2024-04-15", "2024-06-15")
    assert s24.mean() > s18.mean()


def test_disease_risks_for_wheat_field_with_forecast():
    h, d = _fixture("2023_2024")
    field = config.FIELDS["dlg-ww-01"]
    on = date(2024, 5, 25)
    hist = h.loc[:"2024-05-25 23:00"]
    fc = h.loc["2024-05-26 00:00":"2024-05-28 23:00"]     # archive data standing in for a forecast
    risks = rules.disease_risks(field, on, hist, d.loc[:"2024-05-25"], fc)
    assert [r.disease for r in risks] == rules.DISEASES_BY_CROP["winter_wheat"]
    for r in risks:
        assert isinstance(r, DiseaseRisk)
        assert r.source == "agroduet-rules" and r.date == on
        assert 0.0 <= r.score <= 1.0 and r.level == rules.level_for(r.score)
        assert len(r.forecast_scores) == 3 and all(0 <= s <= 1 for s in r.forecast_scores)
        assert r.infection_events_14d >= 0
        assert sum(dr.weight for dr in r.drivers) == pytest.approx(r.score, abs=2e-3)
        assert all(dr.source == "agroduet-rules" for dr in r.drivers)
    by = {r.disease: r for r in risks}
    assert by["septoria_tritici"].infection_events_14d >= 1
    # without forecast: same current scores, no forecast list
    risks_nofc = rules.disease_risks(field, on, hist, d.loc[:"2024-05-25"])
    assert [r.score for r in risks_nofc] == [r.score for r in risks]
    assert all(r.forecast_scores == [] for r in risks_nofc)


def test_spell_event_is_dated_when_the_requirement_is_first_met_not_when_it_ends():
    """Regression (review 2026-11-30): a wet spell that starts on ``on`` and continues into ``on + 1``
    used to be dated to its END day, so appending the next hours (forecast / replay) removed the event
    from ``on``. Events are now dated to the hour the requirement is first met (as on the edge node)."""
    on = pd.Timestamp("2024-05-10")
    h = _hourly("2024-04-20", 25 * 24, temp=16.0, rh=60.0)
    h = _set(h, "2024-05-10 12:00", "2024-05-11 10:00", temp=15.0, rh=97.0)   # 23 h at 15 degC
    z = _zadoks(h, 45)
    hist = h.loc[: "2024-05-10 23:00"]
    full = rules.daily_risk_series("winter_wheat", h, None, z)["brown_rust"]
    hist_only = rules.daily_risk_series("winter_wheat", hist, None, z)["brown_rust"]
    assert _events({"b": full}, "b") == ["2024-05-10"]            # 6 h needed at 15 degC: met at 17:00
    assert full.at[on, "score"] == hist_only.at[on, "score"]
    assert full.at[on, "events_14d"] == hist_only.at[on, "events_14d"] == 1
    # disease_risks: the score of `on` must not change when hours after `on` are supplied
    field = config.FIELDS["dlg-ww-01"]
    zs = pd.Series(45, index=pd.date_range("2024-04-20", "2024-05-14", freq="D"))
    with_fc = rules.disease_risks(field, on.date(), hist, None, h.loc["2024-05-11 00:00":], zadoks=zs)
    without = rules.disease_risks(field, on.date(), hist, None, None, zadoks=zs)
    assert [(r.disease, r.score, r.infection_events_14d) for r in with_fc] ==         [(r.disease, r.score, r.infection_events_14d) for r in without]


@pytest.mark.parametrize("season,start,end", [("2017_2018", "2018-04-01", "2018-06-30"),
                                               ("2023_2024", "2024-04-01", "2024-06-30")])
def test_daily_risk_series_is_causal_on_real_dlg_hours(season, start, end):
    """The score of every day d computed from hours up to the end of d equals the value in the full
    series (no hour after d leaks into d) - all diseases, real ERA5 hours of the DLG grid cell."""
    h, d = _fixture(season)
    field = config.FIELDS["dlg-ww-01"]
    z = ph.growth_stage_series("winter_wheat", ph.season_sowing_date(field, pd.Timestamp(end).date()), d)
    full = rules.daily_risk_series("winter_wheat", h, d, z)
    for day in pd.date_range(start, end, freq="5D"):
        cut = rules.daily_risk_series("winter_wheat", h.loc[: day + pd.Timedelta(hours=23)], d, z)
        for disease, frame in full.items():
            assert cut[disease].at[day, "score"] == frame.at[day, "score"], (disease, day)
            assert cut[disease].at[day, "events_14d"] == frame.at[day, "events_14d"], (disease, day)


def test_disease_risks_barley_maize_and_errors():
    h, d = _fixture("2023_2024")
    on = date(2024, 5, 1)
    barley = rules.disease_risks(config.FIELDS["dlg-wb-01"], on, h.loc[:"2024-05-01 23:00"], d.loc[:"2024-05-01"])
    assert [r.disease for r in barley] == rules.DISEASES_BY_CROP["winter_barley"]
    maize = config.FIELDS["dlg-ww-01"].model_copy(update={"crop": "grain_maize"})
    assert rules.disease_risks(maize, on, h, d) == []
    with pytest.raises(ValueError):
        rules.disease_risks(config.FIELDS["dlg-ww-01"], on, h.loc[:"2024-04-01"], d.loc[:"2024-05-01"])
    z = pd.Series(61, index=pd.date_range("2024-03-01", "2024-05-01", freq="D"))
    with_z = rules.disease_risks(config.FIELDS["dlg-ww-01"], on, h.loc[:"2024-05-01 23:00"], d, zadoks=z)
    assert len(with_z) == 5


def test_contract_compatibility_with_b1_weather_fixtures():
    """Runs on the B1 (weather) fixtures if present: same DataFrame contract, other grid cell."""
    paths = [FIX / n for n in ("weather_daily_dlg.csv", "weather_hourly_dlg_2024.csv",
                               "weather_daily_ach.csv", "weather_hourly_ach_2025.csv")]
    if not all(p.exists() for p in paths):
        pytest.skip("B1 weather fixtures not available")
    dd = pd.read_csv(paths[0], index_col="date", parse_dates=True)
    hd = pd.read_csv(paths[1], index_col="time", parse_dates=True)
    da = pd.read_csv(paths[2], index_col="date", parse_dates=True)
    ha = pd.read_csv(paths[3], index_col="time", parse_dates=True)
    ww = config.FIELDS["dlg-ww-01"]
    risks = rules.disease_risks(ww, date(2024, 5, 25), hd.loc[:"2024-05-25 23:00"], dd.loc[:"2024-05-25"],
                                hd.loc["2024-05-26":"2024-05-28 23:00"])
    assert len(risks) == 5 and all(len(r.forecast_scores) == 3 for r in risks)
    # phenology on B1's grid cell agrees with the B2 fixture within a few days
    _, d24 = _fixture("2023_2024")
    sow = ph.season_sowing_date(ww, date(2024, 6, 1))
    a = ph.stage_dates(ph.simulate("winter_wheat", sow, dd, date(2024, 8, 31)))
    b = ph.stage_dates(ph.simulate("winter_wheat", sow, d24))
    for code in (31, 51, 61, 87):
        assert abs((a[code] - b[code]).days) <= 3
    # secondary site (Cyprus): model is applied (not validated there) - must run end-to-end
    ach = config.FIELDS["ach-wb-01"]
    r_ach = rules.disease_risks(ach, date(2025, 3, 15), ha.loc[:"2025-03-15 23:00"], da.loc[:"2025-03-15"])
    assert [r.disease for r in r_ach] == rules.DISEASES_BY_CROP["winter_barley"]
    gs = ph.growth_stage(ach.crop, ph.season_sowing_date(ach, date(2025, 3, 15)), da, date(2025, 3, 15),
                         lat=config.SITES["ari-acheleia"].lat)
    assert 10 <= gs.zadoks <= 69


# --------------------------------------------------------------------------------------------------
# M4 adapter
# --------------------------------------------------------------------------------------------------
FIELD_GEOM = config.FIELDS["dlg-ww-01"].geometry
LON0, LAT0 = FIELD_GEOM["coordinates"][0][0]
BBOX = (LON0 - 0.002, LAT0 - 0.002, LON0 + 0.008, LAT0 + 0.005)


def test_m4_constant_raster_unit_scale(tmp_path):
    p = m4.write_mock_m4_raster(str(tmp_path / "m4.tif"), BBOX, 0.42)
    with rasterio.open(p) as src:
        assert src.crs.to_string() == "EPSG:4326"
        assert abs(src.res[1] - m4.PIXEL_DEG_LAT) < 1e-9
    assert m4.field_risk_from_m4(p, FIELD_GEOM, "septoria_tritici") == pytest.approx(0.42, abs=1e-6)


def test_m4_percent_scale_is_normalised(tmp_path):
    p = m4.write_mock_m4_raster(str(tmp_path / "m4p.tif"), BBOX, 0.42, percent=True)
    assert m4.field_risk_from_m4(p, FIELD_GEOM, "septoria_tritici") == pytest.approx(0.42, abs=1e-5)
    # integer-coded percent raster (no units tag) is also recognised
    ip = tmp_path / "m4int.tif"
    with rasterio.open(p) as src:
        prof = src.profile | {"dtype": "uint8", "nodata": 255}
        arr = np.full((src.height, src.width), 30, dtype="uint8")
    with rasterio.open(ip, "w", **prof) as dst:
        dst.write(arr, 1)
    assert m4.field_risk_from_m4(str(ip), FIELD_GEOM, "yellow_rust") == pytest.approx(0.30, abs=1e-6)


def test_m4_polygon_masking_with_gradient(tmp_path):
    p = m4.write_mock_m4_raster(str(tmp_path / "grad.tif"), BBOX, 0.5, gradient=True)
    with rasterio.open(p) as src:
        arr = src.read(1)
        cols = np.arange(src.width)
        xs = src.transform.c + (cols + 0.5) * src.transform.a
    ring = np.array(FIELD_GEOM["coordinates"][0])
    inside_cols = (xs >= ring[:, 0].min()) & (xs <= ring[:, 0].max())
    expected = float(arr[0, inside_cols].mean())                 # ramp is constant along columns
    got = m4.field_risk_from_m4(p, FIELD_GEOM, "septoria_tritici")
    assert got == pytest.approx(expected, abs=0.01)
    assert got < 0.5                                                # field lies in the western part


def test_m4_nodata_outside_and_missing(tmp_path):
    p = m4.write_mock_m4_raster(str(tmp_path / "nd.tif"), BBOX, 0.7, nodata_fraction=0.5)
    assert m4.field_risk_from_m4(p, FIELD_GEOM, "septoria_tritici") == pytest.approx(0.7, abs=1e-6)
    far = m4.write_mock_m4_raster(str(tmp_path / "far.tif"), (20.0, 40.0, 20.01, 40.01), 0.9)
    assert m4.field_risk_from_m4(far, FIELD_GEOM, "septoria_tritici") is None
    assert m4.field_risk_from_m4(str(tmp_path / "does_not_exist.tif"), FIELD_GEOM, "septoria_tritici") is None
    all_nd = m4.write_mock_m4_raster(str(tmp_path / "allnd.tif"), BBOX, 0.7, nodata_fraction=1.0)
    assert m4.field_risk_from_m4(all_nd, FIELD_GEOM, "septoria_tritici") is None


def test_m4_tiny_field_and_multiband(tmp_path):
    p = m4.write_mock_m4_raster(str(tmp_path / "tiny.tif"), BBOX, 0.25)
    x, y = LON0 + 0.001, LAT0 + 0.001
    tiny = {"type": "Polygon", "coordinates": [[[x, y], [x + 2e-5, y], [x + 2e-5, y + 2e-5], [x, y + 2e-5], [x, y]]]}
    assert m4.field_risk_from_m4(p, tiny, "septoria_tritici") == pytest.approx(0.25, abs=1e-6)
    mb = tmp_path / "multi.tif"
    with rasterio.open(p) as src:
        prof = src.profile | {"count": 2}
        a = src.read(1)
    with rasterio.open(mb, "w", **prof) as dst:
        dst.write(np.stack([a * 0 + 0.1, a * 0 + 0.8]).astype("float32"))
        dst.set_band_description(1, "septoria_tritici")
        dst.set_band_description(2, "yellow_rust")
    assert m4.field_risk_from_m4(str(mb), FIELD_GEOM, "yellow_rust") == pytest.approx(0.8, abs=1e-6)
    assert m4.field_risk_from_m4(str(mb), FIELD_GEOM, "septoria_tritici") == pytest.approx(0.1, abs=1e-6)
    assert m4.field_risk_from_m4(str(mb), FIELD_GEOM, "brown_rust") is None


def test_m4_named_single_band(tmp_path):
    p = m4.write_mock_m4_raster(str(tmp_path / "named.tif"), BBOX, 0.6, disease="net_blotch")
    with rasterio.open(p) as src:
        assert src.descriptions[0] == "net_blotch"
        assert "NOT NOSTRADAMUS" in src.tags()["source"]
    assert m4.field_risk_from_m4(p, FIELD_GEOM, "net_blotch") == pytest.approx(0.6, abs=1e-6)
    with pytest.raises(ValueError):
        m4.write_mock_m4_raster(str(tmp_path / "bad.tif"), (1.0, 1.0, 0.0, 2.0), 0.5)
