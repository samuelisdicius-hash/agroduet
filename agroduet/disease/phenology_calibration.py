# SPDX-License-Identifier: Apache-2.0
"""Calibration and held-out validation of the phenology thresholds against DWD observations.

Run (from ``prototype/``, offline - only committed fixtures are read)::

    .venv/Scripts/python.exe -m agroduet.disease.phenology_calibration

Data (see ``tests/fixtures/disease_make_dwd_fixture.py`` and ``disease_make_fixtures.py``):

* ``disease_dwd_phenology_bernburg.csv`` - Deutscher Wetterdienst (DWD) phenological observations
  (annual reporters, CC BY 4.0) of winter wheat and winter barley at the stations within 50 km of
  DLG Bernburg-Strenzfeld: sowing, emergence, begin of stem elongation (BBCH 31), begin of heading
  (BBCH 51), begin of milk ripeness (BBCH 75, wheat), begin of yellow ripeness (BBCH 87).
* ``disease_dlg_daily_temp_2004_2025.csv`` - daily air temperature of the DLG grid cell
  (ERA5/ERA5-Land via the Open-Meteo archive).

Procedure: for every station-season with an observed sowing date the threshold-independent clocks
of :func:`agroduet.disease.phenology.development_clocks` are evaluated at the observed stage dates
(PVTT since modelled emergence or thermal time since sowing for BBCH 31/51; thermal time since the
observed BBCH 51 for BBCH 75/87). Thresholds are the **medians** over the calibration seasons
(harvest years 2005-2023 except 2018), rounded to 5 degC-days. Harvest years 2018, 2024 and 2025
are held out and used only for validation (predicted - observed date, in days). A leave-one-year-out
(LOYO) cross-validation over the calibration years is reported as well.

QC applied to the observations (documented, deliberately simple): DWD quality byte 5/7/8
("doubtful", "invalid date", "wrong") dropped; stage dates outside plausibility windows dropped
(BBCH 31: 1 Feb-31 May, BBCH 51: 1 Apr-30 Jun, BBCH 75: 15 May-31 Jul, BBCH 87: 1 Jun-31 Aug of the
harvest year; sowing 15 Aug-15 Dec of the previous year); stages out of chronological order dropped.

Results of the run on 2026-11-30 (reproduced by ``tests/test_phenology.py``; errors = predicted minus
observed date in days, per station-season, each station with its own observed sowing date):

=============  ======  =====  ==========================  ==========================
crop           method  stage  held-out 2018/24/25 n, MAE  LOYO 2005-2023 n, MAE
=============  ======  =====  ==========================  ==========================
winter wheat   pvtt    GS31   18, 12.4 d (bias -1.8)      201, 9.2 d
winter wheat   pvtt    GS51   19, 4.5 d (bias -0.4)       205, 5.4 d
winter wheat   pvtt    GS75   19, 7.1 d (bias -1.2)       192, 8.7 d
winter wheat   pvtt    GS87   19, 5.1 d (bias +0.3)       196, 6.6 d
winter wheat   gdd     GS31   18, 21.8 d                  201, 19.6 d
winter wheat   gdd     GS51   19, 14.9 d                  205, 12.6 d
winter barley  pvtt    GS31   14, 11.9 d (bias -2.4)      159, 9.0 d
winter barley  pvtt    GS51   13, 4.7 d (bias +0.4)       164, 4.8 d
winter barley  pvtt    GS87   13, 2.9 d (bias -0.6)       154, 5.5 d
winter barley  gdd     GS51   13, 13.3 d                  164, 10.8 d
=============  ======  =====  ==========================  ==========================

GS31 ("Schossen") observations are the noisiest DWD phase; the plain thermal-time baseline fails
in the warm 2023/24 winter (wheat GS31 bias -31 d vs -7 d with PVTT).
"""
from __future__ import annotations

from dataclasses import asdict
from datetime import date
from pathlib import Path

import pandas as pd

from .. import config
from . import phenology as ph

FIXTURE_DIR = Path(config.FIXTURE_DIR)
OBS_FILE = FIXTURE_DIR / "disease_dwd_phenology_bernburg.csv"
TEMP_FILE = FIXTURE_DIR / "disease_dlg_daily_temp_2004_2025.csv"
CALIBRATION_YEARS: tuple[int, ...] = tuple(y for y in range(2005, 2024) if y != 2018)
VALIDATION_YEARS: tuple[int, ...] = (2018, 2024, 2025)
BAD_QUALITY_BYTES = {5, 7, 8}
PHASE_COLUMNS = {10: "sowing", 12: "emergence", 15: "gs31", 18: "gs51", 19: "gs75", 21: "gs87"}
STAGE_CODES = {"gs31": 31, "gs51": 51, "gs75": 75, "gs87": 87}
WINDOWS = {  # (month, day) start/end within the harvest year
    "gs31": ((2, 1), (5, 31)),
    "gs51": ((4, 1), (6, 30)),
    "gs75": ((5, 15), (7, 31)),
    "gs87": ((6, 1), (8, 31)),
}


def load_observations(path: Path | str = OBS_FILE) -> pd.DataFrame:
    """Tidy DWD observation fixture with parsed dates."""
    obs = pd.read_csv(path)
    obs["date"] = pd.to_datetime(obs["date"])
    return obs


def load_temperatures(path: Path | str = TEMP_FILE) -> pd.DataFrame:
    """Daily temperature fixture (index ``date``; tmin, tmax, tmean)."""
    return pd.read_csv(path, index_col="date", parse_dates=True)


def station_seasons(obs: pd.DataFrame, crop: str) -> pd.DataFrame:
    """One row per (station, harvest year) with QC'ed stage dates (NaT where missing/rejected)."""
    o = obs[(obs["crop"] == crop) & obs["phase_id"].isin(PHASE_COLUMNS.keys())
            & ~obs["quality_byte"].isin(BAD_QUALITY_BYTES)]
    wide = o.pivot_table(index=["station_id", "harvest_year"], columns="phase_id", values="date",
                         aggfunc="first")
    wide = wide.rename(columns=PHASE_COLUMNS)
    for col in PHASE_COLUMNS.values():
        if col not in wide.columns:
            wide[col] = pd.NaT
    wide = wide[list(PHASE_COLUMNS.values())].copy()
    years = wide.index.get_level_values("harvest_year")
    lo = pd.to_datetime([f"{y - 1}-08-15" for y in years])
    hi = pd.to_datetime([f"{y - 1}-12-15" for y in years])
    ok = (wide["sowing"] >= lo) & (wide["sowing"] <= hi)
    wide.loc[~ok.to_numpy(), "sowing"] = pd.NaT
    for stage, ((m0, d0), (m1, d1)) in WINDOWS.items():
        lo = pd.to_datetime([f"{y}-{m0:02d}-{d0:02d}" for y in years])
        hi = pd.to_datetime([f"{y}-{m1:02d}-{d1:02d}" for y in years])
        ok = (wide[stage] >= lo) & (wide[stage] <= hi)
        wide.loc[~ok.to_numpy(), stage] = pd.NaT
    order = ["sowing", "emergence", "gs31", "gs51", "gs75", "gs87"]
    for i, later in enumerate(order[1:], start=1):
        earlier = wide[order[:i]].max(axis=1)
        bad = wide[later].notna() & earlier.notna() & (wide[later] <= earlier)
        wide.loc[bad, later] = pd.NaT
    station_lat = obs.drop_duplicates("station_id").set_index("station_id")["lat"]
    wide["lat"] = wide.index.get_level_values("station_id").map(station_lat).astype(float)
    return wide[wide["sowing"].notna()]


def clock_values(seasons: pd.DataFrame, temps: pd.DataFrame) -> pd.DataFrame:
    """Model clocks at the observed stage dates for every station-season."""
    rows = []
    t_end = temps.index.max()
    for (sid, year), r in seasons.iterrows():
        end = min(pd.Timestamp(f"{year}-08-31"), t_end)
        if r["sowing"] < temps.index.min() or end <= r["sowing"]:
            continue
        clk = ph.development_clocks(r["sowing"].date(), temps, end.date(), lat=r["lat"])
        rec: dict = {"station_id": sid, "harvest_year": year}
        for stage in ("gs31", "gs51"):
            d = r[stage]
            if pd.notna(d) and d in clk.index and bool(clk.at[d, "emerged"]):
                rec[f"pvtt_{stage}"] = float(clk.at[d, "pvtt"])
                rec[f"gdd_{stage}"] = float(clk.at[d, "gdd"])
        for stage in ("gs75", "gs87"):
            d, d51 = r[stage], r["gs51"]
            if pd.notna(d) and pd.notna(d51) and d in clk.index and d51 in clk.index:
                rec[f"gdd51_{stage}"] = float(clk.at[d, "gdd"] - clk.at[d51, "gdd"])
        rows.append(rec)
    return pd.DataFrame(rows)


def _round5(x: float) -> float:
    return float(5.0 * round(x / 5.0))


def params_from_clocks(clocks: pd.DataFrame, method: ph.Method, crop: str) -> ph.PhenologyParams:
    """Median thresholds (rounded to 5 degC-days) from clock values."""
    def med(col: str) -> float | None:
        if col not in clocks or clocks[col].notna().sum() == 0:
            return None
        return _round5(float(clocks[col].median()))
    g75 = med("gdd51_gs75") if crop == "winter_wheat" else None
    return ph.PhenologyParams(gs31=med(f"{method}_gs31"), gs51=med(f"{method}_gs51"),
                              gdd51_gs75=g75, gdd51_gs87=med("gdd51_gs87"))


def calibrate(crop: str, method: ph.Method = "pvtt", years: tuple[int, ...] = CALIBRATION_YEARS,
              obs: pd.DataFrame | None = None, temps: pd.DataFrame | None = None
              ) -> tuple[ph.PhenologyParams, pd.DataFrame]:
    """Calibrate thresholds for ``crop`` on the given harvest years; returns (params, clock table)."""
    obs = load_observations() if obs is None else obs
    temps = load_temperatures() if temps is None else temps
    seasons = station_seasons(obs, crop)
    seasons = seasons[seasons.index.get_level_values("harvest_year").isin(years)]
    clocks = clock_values(seasons, temps)
    return params_from_clocks(clocks, method, crop), clocks


def validate(crop: str, params: ph.PhenologyParams, method: ph.Method = "pvtt",
             years: tuple[int, ...] = VALIDATION_YEARS, obs: pd.DataFrame | None = None,
             temps: pd.DataFrame | None = None) -> pd.DataFrame:
    """Predicted minus observed dates (days) for every station-season and stage in ``years``."""
    obs = load_observations() if obs is None else obs
    temps = load_temperatures() if temps is None else temps
    seasons = station_seasons(obs, crop)
    seasons = seasons[seasons.index.get_level_values("harvest_year").isin(years)]
    rows = []
    for (sid, year), r in seasons.iterrows():
        end = min(pd.Timestamp(f"{year}-08-31"), temps.index.max())
        if end <= r["sowing"]:
            continue
        sim = ph.simulate(crop, r["sowing"].date(), temps, end.date(), lat=r["lat"], method=method,
                          params=params)
        pred = ph.stage_dates(sim, tuple(STAGE_CODES.values()))
        for stage, code in STAGE_CODES.items():
            if pd.isna(r[stage]) or pred.get(code) is None:
                continue
            obs_d = r[stage].date()
            rows.append({"station_id": sid, "harvest_year": year, "stage": stage,
                         "observed": obs_d, "predicted": pred[code],
                         "error_days": (pred[code] - obs_d).days})
    return pd.DataFrame(rows)


def summarise(errors: pd.DataFrame) -> pd.DataFrame:
    """n, bias, MAE and median absolute error (days) per stage (and year if present)."""
    if errors.empty:
        return pd.DataFrame()
    g = errors.groupby("stage")["error_days"]
    return pd.DataFrame({"n": g.size(), "bias_days": g.mean().round(1),
                         "mae_days": g.apply(lambda s: s.abs().mean()).round(1),
                         "medae_days": g.apply(lambda s: s.abs().median()).round(1)})


def loyo(crop: str, method: ph.Method = "pvtt", obs: pd.DataFrame | None = None,
         temps: pd.DataFrame | None = None) -> pd.DataFrame:
    """Leave-one-year-out errors over the calibration years (re-calibrating for every fold)."""
    obs = load_observations() if obs is None else obs
    temps = load_temperatures() if temps is None else temps
    seasons = station_seasons(obs, crop)
    seasons = seasons[seasons.index.get_level_values("harvest_year").isin(CALIBRATION_YEARS)]
    clocks = clock_values(seasons, temps)
    frames = []
    for year in CALIBRATION_YEARS:
        train = clocks[clocks["harvest_year"] != year]
        if train.empty:
            continue
        p = params_from_clocks(train, method, crop)
        errs = validate(crop, p, method, years=(year,), obs=obs, temps=temps)
        frames.append(errs)
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def report() -> dict:
    """Calibrate both crops and methods, validate on held-out years; returns a nested dict."""
    obs, temps = load_observations(), load_temperatures()
    out: dict = {}
    for crop in ("winter_wheat", "winter_barley"):
        for method in ("pvtt", "gdd"):
            params, clocks = calibrate(crop, method, obs=obs, temps=temps)
            errs = validate(crop, params, method, obs=obs, temps=temps)
            loyo_errs = loyo(crop, method, obs=obs, temps=temps)
            out[(crop, method)] = {
                "params": asdict(params),
                "n_calibration_seasons": int(len(clocks)),
                "heldout": summarise(errs),
                "heldout_by_year": {y: summarise(e) for y, e in errs.groupby("harvest_year")},
                "loyo": summarise(loyo_errs),
                "errors": errs,
            }
    return out


def dlg_demo_dates(on_years: tuple[int, ...] = (2018, 2024)) -> pd.DataFrame:
    """Predicted key-stage dates for the DLG demo fields' sowing month/day in the given harvest years."""
    temps = load_temperatures()
    rows = []
    for fid in ("dlg-ww-01", "dlg-wb-01"):
        field = config.FIELDS[fid]
        site = config.SITES[field.site_id]
        for year in on_years:
            sowing = ph.season_sowing_date(field, date(year, 6, 1))
            sim = ph.simulate(field.crop, sowing, temps, date(year, 8, 31), lat=site.lat)
            sd = ph.stage_dates(sim)
            rows.append({"field": fid, "crop": field.crop, "harvest_year": year, "sowing": sowing,
                         **{f"GS{k}": v for k, v in sd.items()}})
    return pd.DataFrame(rows)


def main() -> None:  # pragma: no cover - CLI report
    """Print calibration and validation results."""
    pd.set_option("display.width", 200)
    res = report()
    for (crop, method), r in res.items():
        print(f"\n=== {crop} / {method}: params {r['params']} (n={r['n_calibration_seasons']} seasons)")
        print("held-out 2018/2024/2025:\n", r["heldout"].to_string())
        for y, s in r["heldout_by_year"].items():
            print(f"  {y}:\n", s.to_string())
        print("LOYO over calibration years:\n", r["loyo"].to_string())
    print("\nDLG demo fields (config sowing month/day):\n", dlg_demo_dates().to_string())


if __name__ == "__main__":  # pragma: no cover
    main()
