# SPDX-License-Identifier: Apache-2.0
"""Tests for agroduet.disease.phenology (offline; fixtures in tests/fixtures/disease_*)."""
from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd
import pytest

from agroduet import config
from agroduet.disease import phenology as ph
from agroduet.disease import phenology_calibration as pc
from agroduet.models import FieldParcel, GrowthStage

FIX = config.FIXTURE_DIR


def _daily(season: str) -> pd.DataFrame:
    return pd.read_csv(FIX / f"disease_dlg_daily_{season}.csv", index_col="date", parse_dates=True)


def _const_daily(start: date, days: int, tmean) -> pd.DataFrame:
    idx = pd.date_range(start, periods=days, freq="D", name="date")
    t = np.asarray(tmean(idx) if callable(tmean) else np.full(days, float(tmean)))
    return pd.DataFrame({"tmin": t - 4.0, "tmax": t + 4.0, "tmean": t}, index=idx)


def _field(sowing: date, crop: str = "winter_wheat") -> FieldParcel:
    base = config.FIELDS["dlg-ww-01"]
    return base.model_copy(update={"sowing_date": sowing, "crop": crop})


# --- season_sowing_date ---------------------------------------------------------------------------
def test_season_sowing_date_picks_latest_on_or_before():
    f = _field(date(2025, 10, 8))
    assert ph.season_sowing_date(f, date(2018, 6, 1)) == date(2017, 10, 8)
    assert ph.season_sowing_date(f, date(2025, 10, 8)) == date(2025, 10, 8)
    assert ph.season_sowing_date(f, date(2025, 10, 7)) == date(2024, 10, 8)
    assert ph.season_sowing_date(f, date(2026, 3, 1)) == date(2025, 10, 8)


def test_season_sowing_date_feb29_fallback():
    f = _field(date(2024, 2, 29), crop="spring_barley")
    assert ph.season_sowing_date(f, date(2025, 3, 1)) == date(2025, 2, 28)


# --- building blocks ------------------------------------------------------------------------------
def test_label_keys():
    assert ph.label_key(5) == "gs.emergence"
    assert ph.label_key(12) == "gs.emergence"
    assert ph.label_key(25) == "gs.tillering"
    assert ph.label_key(31) == "gs.stem_elongation"
    assert ph.label_key(45) == "gs.booting"
    assert ph.label_key(55) == "gs.heading"
    assert ph.label_key(65) == "gs.flowering"
    assert ph.label_key(75) == "gs.grain_fill"
    assert ph.label_key(85) == "gs.grain_fill"
    assert ph.label_key(92) == "gs.ripening"


def test_photoperiod_is_physically_plausible():
    lat = 51.812
    summer = float(ph.photoperiod_hours(lat, 172))
    winter = float(ph.photoperiod_hours(lat, 355))
    assert 16.5 < summer < 19.0          # includes civil-twilight-like -4 deg convention
    assert 7.5 < winter < 9.5
    eq = ph.photoperiod_hours(0.0, np.array([80, 172, 355]))
    assert np.all(np.abs(eq - eq.mean()) < 0.3)   # ~constant at the equator
    assert ph.photoperiod_factor(np.array([5.0]))[0] == 0.0
    assert ph.photoperiod_factor(np.array([12.0]))[0] == pytest.approx(0.5)
    assert ph.photoperiod_factor(np.array([18.0]))[0] == 1.0


def test_vernalisation_and_effective_temperature_shapes():
    v = ph.vernalisation_rate(np.array([-5.0, 0.0, 4.0, 7.0, 10.0, 13.5, 17.0, 20.0]))
    assert v.tolist() == pytest.approx([0.0, 0.5, 1.0, 1.0, 1.0, 0.5, 0.0, 0.0])
    te = ph.effective_temperature(np.array([0.5, 11.0, 32.0, 36.0, 41.0]))
    assert te.tolist() == pytest.approx([0.0, 10.0, 31.0, 15.5, 0.0])


# --- model behaviour on synthetic weather ---------------------------------------------------------
def test_warmer_spring_develops_faster():
    sow = date(2020, 10, 1)

    def clim(offset: float):
        def f(idx):
            doy = idx.day_of_year.to_numpy()
            return 9.0 + offset - 9.0 * np.cos(2 * np.pi * (doy - 15) / 365.0)
        return f

    cold = ph.stage_dates(ph.simulate("winter_wheat", sow, _const_daily(sow, 330, clim(0.0))))
    warm = ph.stage_dates(ph.simulate("winter_wheat", sow, _const_daily(sow, 330, clim(2.0))))
    assert warm[31] is not None and cold[31] is not None
    assert warm[31] < cold[31]
    assert warm[61] < cold[61]


def test_no_vernalisation_no_stem_elongation():
    """At a constant 18 degC the vernalisation rate is 0 (Rezaei et al. 2018) -> no GS31 (pvtt)."""
    sow = date(2020, 10, 1)
    sim = ph.simulate("winter_wheat", sow, _const_daily(sow, 300, 18.0))
    assert sim["zadoks"].max() < 31
    # the plain thermal-time baseline ignores vernalisation and does reach GS31
    sim_gdd = ph.simulate("winter_wheat", sow, _const_daily(sow, 300, 18.0), method="gdd")
    assert sim_gdd["zadoks"].max() >= 31


def test_tmin_tmax_fallback_when_tmean_missing():
    d = _daily("2017_2018")
    sow = date(2017, 10, 8)
    a = ph.growth_stage("winter_wheat", sow, d, date(2018, 5, 1))
    b = ph.growth_stage("winter_wheat", sow, d.drop(columns=["tmean"]), date(2018, 5, 1))
    assert abs(a.zadoks - b.zadoks) <= 4


def test_input_validation():
    d = _daily("2017_2018")
    with pytest.raises(ValueError):
        ph.growth_stage("winter_wheat", date(2017, 8, 1), d, date(2018, 5, 1))   # data after sowing
    with pytest.raises(ValueError):
        ph.growth_stage("winter_wheat", date(2017, 10, 8), d.loc[:"2018-03-01"], date(2018, 5, 1))
    with pytest.raises(ValueError):
        ph.growth_stage("winter_wheat", date(2017, 10, 8), d, date(2017, 9, 1))
    with pytest.raises(ValueError):
        ph.growth_stage("grain_maize", date(2017, 10, 8), d, date(2018, 5, 1))
    gappy = d.copy()
    gappy.loc["2018-01-01":"2018-01-10", ["tmean", "tmin", "tmax"]] = np.nan
    with pytest.raises(ValueError):
        ph.growth_stage("winter_wheat", date(2017, 10, 8), gappy, date(2018, 5, 1))
    short_gap = d.copy()
    short_gap.loc["2018-01-01":"2018-01-02", ["tmean", "tmin", "tmax"]] = np.nan
    assert ph.growth_stage("winter_wheat", date(2017, 10, 8), short_gap, date(2018, 5, 1)).zadoks > 0


def test_stale_data_tolerance():
    d = _daily("2017_2018").loc[:"2018-04-28"]
    gs = ph.growth_stage("winter_wheat", date(2017, 10, 8), d, date(2018, 5, 1))
    assert gs.date == date(2018, 5, 1)


# --- real seasons at DLG Bernburg ------------------------------------------------------------------
@pytest.mark.parametrize("season", ["2017_2018", "2023_2024"])
@pytest.mark.parametrize("crop", ["winter_wheat", "winter_barley"])
def test_zadoks_series_monotonic_and_complete(season, crop):
    d = _daily(season)
    field = config.FIELDS["dlg-ww-01" if crop == "winter_wheat" else "dlg-wb-01"]
    sow = ph.season_sowing_date(field, date(int(season[-4:]), 6, 1))
    z = ph.growth_stage_series(crop, sow, d)
    assert z.name == "zadoks"
    assert z.index[0].date() == sow
    assert (z.diff().dropna() >= 0).all()
    assert z.iloc[0] < 10
    assert z.iloc[-1] == 92                       # ripe by 31 August
    assert set(z.unique()) <= set(range(0, 100))


@pytest.mark.parametrize("season", ["2017_2018", "2023_2024"])
def test_growth_stage_object(season):
    d = _daily(season)
    year = int(season[-4:])
    gs = ph.growth_stage("winter_wheat", date(year - 1, 10, 8), d, date(year, 5, 1))
    assert isinstance(gs, GrowthStage)
    assert gs.source == "agroduet-gdd"
    assert gs.label_key == ph.label_key(gs.zadoks)
    assert 30 <= gs.zadoks <= 49                  # stem elongation / booting on 1 May
    expected_gdd = d.loc[f"{year - 1}-10-08":f"{year}-05-01", "tmean"].clip(lower=0).sum()
    assert gs.gdd_since_sowing == pytest.approx(expected_gdd, abs=0.1)


@pytest.mark.parametrize("year", [2018, 2024])
def test_plausible_dates_for_dlg_demo_fields(year):
    """Bernburg plausibility: wheat GS31 in April, flowering late May-mid June, ripe in July;
    barley heading 1-3 weeks before wheat (DWD observed 2018/2024 medians: wheat GS31 22 Apr /
    10 Apr, heading 22 May / 20 May)."""
    d = _daily(f"{year - 1}_{year}")
    ww, wb = config.FIELDS["dlg-ww-01"], config.FIELDS["dlg-wb-01"]
    sw = ph.stage_dates(ph.simulate("winter_wheat", ph.season_sowing_date(ww, date(year, 6, 1)), d))
    sb = ph.stage_dates(ph.simulate("winter_barley", ph.season_sowing_date(wb, date(year, 6, 1)), d))
    assert date(year, 4, 1) <= sw[31] <= date(year, 4, 30)
    assert date(year, 5, 10) <= sw[51] <= date(year, 6, 5)
    assert date(year, 5, 15) <= sw[61] <= date(year, 6, 20)
    assert date(year, 6, 15) <= sw[87] <= date(year, 7, 20)
    assert date(year, 7, 1) <= sw[92] <= date(year, 8, 10)
    lead = (sw[51] - sb[51]).days
    assert 7 <= lead <= 21
    assert sb[87] < sw[87]


# --- calibration provenance and held-out validation ----------------------------------------------
@pytest.fixture(scope="module")
def dwd_data():
    return pc.load_observations(), pc.load_temperatures()


@pytest.mark.parametrize("crop", ["winter_wheat", "winter_barley"])
@pytest.mark.parametrize("method", ["pvtt", "gdd"])
def test_calibration_reproduces_constants(dwd_data, crop, method):
    obs, temps = dwd_data
    params, clocks = pc.calibrate(crop, method, obs=obs, temps=temps)
    assert params == ph.CALIBRATED[crop][method]
    assert len(clocks) >= 150
    assert set(clocks["harvest_year"]).isdisjoint(pc.VALIDATION_YEARS)


def test_calibrated_flowering_pvtt_within_published_range():
    """Rezaei et al. (2018) report PVTT emergence->flowering of 554-768 degC-days for 12 cultivars."""
    p = ph.CALIBRATED["winter_wheat"]["pvtt"]
    assert 554 <= p.gs51 + ph.HEADING_TO_FLOWERING_PVTT <= 768


@pytest.mark.parametrize("crop", ["winter_wheat", "winter_barley"])
def test_heldout_validation_errors(dwd_data, crop):
    """Held-out harvest years 2018/2024/2025 (never used for calibration). Thresholds are
    regression guards slightly above the errors measured on 2026-11-30 (wheat MAE: GS31 12.4 d,
    GS51 4.5 d, GS75 7.1 d, GS87 5.1 d; barley: GS31 11.9 d, GS51 4.7 d, GS87 2.9 d)."""
    obs, temps = dwd_data
    errs = pc.validate(crop, ph.CALIBRATED[crop]["pvtt"], "pvtt", obs=obs, temps=temps)
    summ = pc.summarise(errs)
    assert summ.loc["gs51", "n"] >= 10
    assert summ.loc["gs31", "mae_days"] <= 14.0
    assert summ.loc["gs51", "mae_days"] <= 7.0
    assert summ.loc["gs87", "mae_days"] <= 7.0
    assert abs(summ.loc["gs51", "bias_days"]) <= 5.0
    if crop == "winter_wheat":
        assert summ.loc["gs75", "mae_days"] <= 10.0
    # the photo-vernal-thermal clock must beat plain thermal time on the same held-out data
    errs_gdd = pc.validate(crop, ph.CALIBRATED[crop]["gdd"], "gdd", obs=obs, temps=temps)
    summ_gdd = pc.summarise(errs_gdd)
    for stage in ("gs31", "gs51"):
        assert summ.loc[stage, "mae_days"] < summ_gdd.loc[stage, "mae_days"]


def test_station_season_qc(dwd_data):
    obs, _ = dwd_data
    s = pc.station_seasons(obs, "winter_wheat")
    assert len(s) > 200
    ordered = s.dropna(subset=["gs31", "gs51"])
    assert (ordered["gs51"] > ordered["gs31"]).all()
    assert (s["sowing"].dt.month.isin([8, 9, 10, 11, 12])).all()


def test_loyo_cross_validation_and_demo_dates(dwd_data):
    """Leave-one-year-out over the calibration years (re-calibrated per fold); measured 2026-11-30:
    wheat GS31 MAE 9.2 d, GS51 5.4 d."""
    obs, temps = dwd_data
    summ = pc.summarise(pc.loyo("winter_wheat", "pvtt", obs=obs, temps=temps))
    assert summ.loc["gs51", "n"] >= 150
    assert summ.loc["gs51", "mae_days"] <= 7.0
    assert summ.loc["gs31", "mae_days"] <= 12.0
    demo = pc.dlg_demo_dates()
    assert set(demo["field"]) == {"dlg-ww-01", "dlg-wb-01"}
    assert set(demo["harvest_year"]) == {2018, 2024}
    assert (demo["GS31"] < demo["GS61"]).all() and (demo["GS61"] < demo["GS92"]).all()
