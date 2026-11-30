# SPDX-License-Identifier: Apache-2.0
"""Offline tests of the scientific-validation helpers (``validation/science``).

Run from ``prototype/``: ``.venv/Scripts/python.exe -m pytest validation/science/tests -q``
(not part of the default ``testpaths``; no network access needed).
"""
from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

SCIENCE = Path(__file__).resolve().parents[1]
ROOT = SCIENCE.parents[1]
for p in (str(ROOT), str(SCIENCE)):
    if p not in sys.path:
        sys.path.insert(0, p)

import _common  # noqa: E402
import sources  # noqa: E402
from agroduet import config  # noqa: E402
from agroduet.drought import indicators as ind  # noqa: E402


def test_latest_lookup_matches_b1_latest():
    idx = pd.date_range("2020-01-01", "2020-03-31", freq="D")
    rng = np.random.default_rng(1)
    s = pd.Series(rng.normal(size=idx.size), index=idx)
    s.iloc[10:25] = np.nan          # a 15-day gap (longer than the 10-day lag)
    s.iloc[40:45] = np.nan          # a 5-day gap
    look = _common.LatestLookup(s)
    for t in list(idx) + [idx[-1] + pd.Timedelta(days=k) for k in (1, 5, 10, 11, 30)] + [idx[0] - pd.Timedelta(days=1)]:
        expected = ind._latest(s, t, ind.MAX_DATA_LAG_DAYS)[0]
        got = look(t)
        assert (expected is None and got is None) or got == pytest.approx(expected), t


def test_replica_equals_assess_drought_on_fixture_days():
    daily = pd.read_csv(_common.FIXTURES / "weather_daily_dlg.csv", index_col=0, parse_dates=True)
    days = pd.DatetimeIndex(["2003-06-15", "2018-06-20", "2024-05-20"])
    table = _common.daily_cdi_classes(daily, days)
    res = _common.replica_check(config.FIELDS["dlg-ww-01"], daily, table, list(days))
    assert res["class_identical"] == 3
    assert res["indicators_within_rounding"] == 3


def test_contingency_scores():
    pred = [True, True, False, False, True, False]
    obs = [True, False, True, False, True, False]
    c = _common.contingency(pred, obs)
    assert (c["hits"], c["false_alarms"], c["misses"], c["correct_negatives"]) == (2, 1, 1, 2)
    assert c["hit_rate_pod"] == pytest.approx(2 / 3)
    assert c["false_alarm_rate_pofd"] == pytest.approx(1 / 3)
    assert c["false_alarm_ratio_far"] == pytest.approx(1 / 3)


def test_contingency_handles_empty_classes():
    c = _common.contingency([False, False], [False, False])
    assert c["hit_rate_pod"] is None and c["false_alarm_rate_pofd"] == 0.0


def test_detrend_linear_removes_exact_trend():
    years = np.arange(2000, 2010)
    det = _common.detrend_linear(years, 50 + 0.5 * (years - 2000))
    assert det["slope_per_year"] == pytest.approx(0.5)
    assert np.allclose(det["anomaly_rel"], 0.0, atol=1e-12)


def test_error_stats():
    e = _common.error_stats([2, -2, 4, np.nan])
    assert e["n"] == 3 and e["bias"] == pytest.approx(4 / 3) and e["mae"] == pytest.approx(8 / 3)
    assert e["max_abs"] == 4


def test_number_and_label_parsing_of_official_tables():
    assert sources._num("69,7") == pytest.approx(69.7)
    assert sources._num("63.1") == pytest.approx(63.1)
    assert sources._num("72.400000000000006") == pytest.approx(72.4)
    assert np.isnan(sources._num(".")) and np.isnan(sources._num("-")) and np.isnan(sources._num(None))
    assert "winterweizen" in sources._norm("Winter-\nweizen\nin dt/ha")


def test_haversine_bernburg_station():
    site = config.SITES["dlg-bernburg"]
    d = sources.haversine_km(site.lat, site.lon, 51.82, 11.71)   # DWD station 445 Bernburg/Saale (Nord)
    assert 0.5 < d < 1.5


@pytest.mark.parametrize("name", ["reference_drought_years.json", "reference_disease_years.json"])
def test_reference_files_are_complete(name):
    ref = json.loads((SCIENCE / name).read_text(encoding="utf-8"))
    assert ref["sources"]
    for src in ref["sources"]:
        assert src["url"].startswith("https://") and src["retrieved"] == "2026-11-30"
        years = src.get("years") or [y for st in src.get("statements", []) for y in st["years"]]
        assert years and all(1991 <= y <= 2025 for y in years)


def test_drought_reference_years_fixed_before_backtest():
    ref = json.loads((SCIENCE / "reference_drought_years.json").read_text(encoding="utf-8"))
    years = sorted({y for s in ref["sources"] for y in s["years"]})
    assert years == [2003, 2015, 2018, 2019, 2020, 2022]
    assert [c["years"] for c in ref["considered_not_counted"]] == [[2025]]


def test_ndvi_summary_counts_from_fixture():
    import ndvi_summary

    df, meta = ndvi_summary.load("dlg-ww-01")
    s = ndvi_summary.summarise(df, meta)
    assert s["acquisitions"] == len(df)
    assert s["valid_scenes"] == meta["run"]["n_valid_scenes"]
    assert s["first"] >= "2020-01-01" and s["last"] <= "2024-12-31"
    assert 0 < s["anomaly_z_computable"]["n"] <= s["valid_scenes"]


def test_season_index_lengths():
    import drought_backtest
    import cyprus_dry_run

    assert len(drought_backtest.season_index(2020)) == 122
    assert len(cyprus_dry_run.season_days(2024)) == date(2024, 5, 31).toordinal() - date(2023, 11, 1).toordinal() + 1
