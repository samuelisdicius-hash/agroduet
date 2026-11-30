# SPDX-License-Identifier: Apache-2.0
"""S3 - Phenology check: AgroDuet growth-stage dates vs. DWD phenological observations (winter wheat).

Observations: Deutscher Wetterdienst, phenology network "annual reporters", winter wheat (object 202),
stations within 40 km of the DLG site Bernburg-Strenzfeld (50 km reported for comparison), harvest years
1992-2025 (``sources.dwd_pheno_winter_wheat``). DWD phases: 15 "Schossen Beginn" (begin of stem elongation,
BBCH 31), 18 "Aehrenschieben Beginn" (begin of heading, BBCH 51), 21 "Gelbreife Beginn" (yellow ripeness,
BBCH 87); 10 sowing and 12 emergence for the start of the simulation.

Model: :func:`agroduet.disease.phenology.simulate` with the operational (DWD-calibrated) parameters, driven by
the engine's daily ERA5 temperature of the DLG grid cell (``tests/fixtures/weather_daily_dlg.csv``).

IMPORTANT - what is and what is not independent: B2 calibrated the GS31/GS51/GS87 thresholds on DWD
observations of these stations (harvest years 2005-2023 except 2018; median thermal time). Errors for those
years are an in-sample fit. Out-of-sample are (a) harvest years 1992-2004 - never seen by the calibration
(B2's fixture starts with reference year 2003) - and (b) B2's held-out years 2018, 2024, 2025.

Two modes:

* ``station``: every station-season with an observed sowing date, simulated from that sowing date with the
  station's latitude (photoperiod) - tests the thermal-time model itself;
* ``product``: what a farmer sees on the demo field dlg-ww-01 (sowing fixed to 8 October, site latitude),
  compared with the median observed date of all stations <= 40 km in that year.

A climatology baseline (median day of year of the same phase in all OTHER years, leave-one-year-out) shows
whether the model adds skill. Temperature-input sensitivity: the product mode is repeated with B2's
calibration temperature file (``disease_dlg_daily_temp_2004_2025.csv``).

QC (documented, simple): DWD quality bytes 5 (doubtful), 7 (invalid date), 8 (wrong) removed; plausibility
windows sowing 15 Aug-15 Dec (previous year), BBCH 31 1 Feb-31 May, BBCH 51 1 Apr-30 Jun, BBCH 87 1 Jun-31 Aug;
stages out of chronological order removed.

Run from ``prototype/``: ``.venv/Scripts/python.exe validation/science/phenology_check.py``
Writes ``validation/results/science_phenology_dwd.json``, ``..._errors.csv`` and ``.png``.
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from _common import (COLORS, FIXTURES, RESULTS, config, error_stats, fixture_info, header, plt_style, rel,
                     setup_stdout, write_json)
import sources
from agroduet.disease import phenology as ph

SCRIPT = "validation/science/phenology_check.py"
OUT_JSON = RESULTS / "science_phenology_dwd.json"
OUT_CSV = RESULTS / "science_phenology_dwd_errors.csv"
OUT_PNG = RESULTS / "science_phenology_dwd.png"

RADIUS_KM = 40.0
RADIUS_ALT_KM = 50.0
PHASES = {10: "sowing", 12: "emergence", 15: "gs31", 18: "gs51", 21: "gs87"}
TARGETS = {"gs31": 31, "gs51": 51, "gs87": 87}
BAD_QB = {5, 7, 8}
WINDOWS = {"gs31": ((2, 1), (5, 31)), "gs51": ((4, 1), (6, 30)), "gs87": ((6, 1), (8, 31))}
B2_CALIBRATION_YEARS = tuple(y for y in range(2005, 2024) if y != 2018)
B2_HELDOUT_YEARS = (2018, 2024, 2025)
INDEPENDENT_YEARS = tuple(range(1992, 2005))
FIELD_ID = "dlg-ww-01"


def subset_of(year: int) -> str:
    if year in B2_CALIBRATION_YEARS:
        return "b2_calibration_years_in_sample"
    if year in B2_HELDOUT_YEARS:
        return "b2_heldout_2018_2024_2025"
    if year in INDEPENDENT_YEARS:
        return "independent_1992_2004"
    return "other"


def observations(radius_km: float) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """QC'ed station-season table (one row per station and harvest year) and the station list."""
    rows, prov = sources.dwd_pheno_winter_wheat()
    st = sources.dwd_pheno_stations().set_index("Stations_id")
    rows = rows[rows["Phase_id"].isin(PHASES)].copy()
    rows["date"] = pd.to_datetime(rows["Eintrittsdatum"].astype(str), format="%Y%m%d", errors="coerce")
    rows = rows.dropna(subset=["date"])
    n_raw = len(rows)
    rows = rows[~rows["Eintrittsdatum_QB"].isin(BAD_QB)]
    n_qb = n_raw - len(rows)
    autumn = rows["Phase_id"].isin([10, 12]) & (rows["date"].dt.month >= 7)
    rows["harvest_year"] = rows["date"].dt.year + autumn.astype(int)
    rows = rows.sort_values("file").drop_duplicates(["Stations_id", "harvest_year", "Phase_id"], keep="last")
    wide = rows.pivot_table(index=["Stations_id", "harvest_year"], columns="Phase_id", values="date", aggfunc="first")
    wide = wide.rename(columns=PHASES)
    for c in PHASES.values():
        if c not in wide.columns:
            wide[c] = pd.NaT
    years = wide.index.get_level_values("harvest_year")
    n_window = 0
    ok = (wide["sowing"] >= pd.to_datetime([f"{y - 1}-08-15" for y in years])) & \
         (wide["sowing"] <= pd.to_datetime([f"{y - 1}-12-15" for y in years]))
    n_window += int((wide["sowing"].notna() & ~ok).sum())
    wide.loc[~ok.to_numpy(), "sowing"] = pd.NaT
    for stage, ((m0, d0), (m1, d1)) in WINDOWS.items():
        lo = pd.to_datetime([f"{y}-{m0:02d}-{d0:02d}" for y in years])
        hi = pd.to_datetime([f"{y}-{m1:02d}-{d1:02d}" for y in years])
        ok = (wide[stage] >= lo) & (wide[stage] <= hi)
        n_window += int((wide[stage].notna() & ~ok).sum())
        wide.loc[~ok.to_numpy(), stage] = pd.NaT
    order = ["sowing", "emergence", "gs31", "gs51", "gs87"]
    n_order = 0
    for i, later in enumerate(order[1:], start=1):
        earlier = wide[order[:i]].max(axis=1)
        bad = wide[later].notna() & earlier.notna() & (wide[later] <= earlier)
        n_order += int(bad.sum())
        wide.loc[bad, later] = pd.NaT
    sid = wide.index.get_level_values("Stations_id")
    wide["lat"] = st.loc[sid, "geograph.Breite"].astype(float).to_numpy()
    wide["dist_km"] = st.loc[sid, "dist_km"].astype(float).to_numpy()
    wide["station_name"] = st.loc[sid, "Stationsname"].to_numpy()
    wide = wide[wide["dist_km"] <= radius_km]
    wide = wide[(wide.index.get_level_values("harvest_year") >= 1992) & (wide.index.get_level_values("harvest_year") <= 2025)]
    qc = {"rows_phases_used": n_raw, "removed_quality_byte_5_7_8": n_qb, "removed_outside_windows": n_window,
          "removed_out_of_order": n_order}
    stations = (wide.reset_index().groupby("Stations_id")
                .agg(name=("station_name", "first"), dist_km=("dist_km", "first"), lat=("lat", "first"),
                     seasons=("harvest_year", "nunique"), first=("harvest_year", "min"), last=("harvest_year", "max")))
    return wide, stations, {"qc": qc, "provenance": prov}


def doy(d: pd.Timestamp | date | None) -> float:
    if d is None or pd.isna(d):
        return np.nan
    return float(pd.Timestamp(d).dayofyear)


def station_mode(wide: pd.DataFrame, temps: pd.DataFrame) -> pd.DataFrame:
    """Model errors for every station-season with an observed sowing date."""
    rows = []
    t_end = temps.index.max()
    for (sid, year), r in wide.iterrows():
        if pd.isna(r["sowing"]) or r[list(TARGETS)].isna().all():
            continue
        end = min(pd.Timestamp(year, 8, 31), t_end)
        if r["sowing"] < temps.index.min():
            continue
        sim = ph.simulate("winter_wheat", r["sowing"].date(), temps, end.date(), lat=float(r["lat"]))
        pred = ph.stage_dates(sim, tuple(TARGETS.values()))
        for stage, code in TARGETS.items():
            if pd.isna(r[stage]):
                continue
            p = pred.get(code)
            rows.append({"station_id": int(sid), "station_name": r["station_name"], "dist_km": round(float(r["dist_km"]), 1),
                         "harvest_year": int(year), "subset": subset_of(int(year)), "stage": stage,
                         "sowing": r["sowing"].date(), "observed": r[stage].date(),
                         "predicted": p, "error_days": (p - r[stage].date()).days if p is not None else np.nan,
                         "observed_doy": doy(r[stage])})
    err = pd.DataFrame(rows)
    # leave-one-year-out climatology baseline (median DOY of the same stage in all other years)
    base = []
    for _, r in err.iterrows():
        other = err[(err["stage"] == r["stage"]) & (err["harvest_year"] != r["harvest_year"])]["observed_doy"]
        base.append(float(other.median()) - r["observed_doy"] if len(other) else np.nan)
    err["climatology_error_days"] = base
    return err


def product_mode(wide: pd.DataFrame, temps: pd.DataFrame, temps_alt: pd.DataFrame | None) -> pd.DataFrame:
    """Demo-field predictions (sowing 8 Oct, site latitude) vs. the yearly median of all stations."""
    field = config.FIELDS[FIELD_ID]
    site = config.SITES[field.site_id]
    obs = wide.reset_index().groupby("harvest_year")
    rows = []
    for year, g in obs:
        sowing = date(year - 1, field.sowing_date.month, field.sowing_date.day)
        if pd.Timestamp(sowing) < temps.index.min():
            continue
        end = date(year, 8, 31)
        sim = ph.simulate(field.crop, sowing, temps, min(pd.Timestamp(end), temps.index.max()).date(), lat=site.lat)
        pred = ph.stage_dates(sim, tuple(TARGETS.values()))
        alt = None
        if temps_alt is not None and pd.Timestamp(sowing) >= temps_alt.index.min() and pd.Timestamp(end) <= temps_alt.index.max():
            sim2 = ph.simulate(field.crop, sowing, temps_alt, end, lat=site.lat)
            alt = ph.stage_dates(sim2, tuple(TARGETS.values()))
        for stage, code in TARGETS.items():
            vals = g[stage].dropna()
            if vals.empty:
                continue
            med_doy = float(np.median(vals.dt.day_of_year))          # may end in .5 for an even number of stations
            sow = g["sowing"].dropna()
            p = pred.get(code)
            rows.append({"harvest_year": int(year), "subset": subset_of(int(year)), "stage": stage,
                         "n_stations": int(vals.size), "observed_median_doy": med_doy,
                         "observed_median": (pd.Timestamp(year, 1, 1) + pd.Timedelta(days=int(np.floor(med_doy)) - 1)).date(),
                         "observed_iqr_days": float(np.subtract(*np.percentile(vals.dt.day_of_year, [75, 25]))),
                         "observed_sowing_median": ((pd.Timestamp(year - 1, 1, 1) + pd.Timedelta(
                             days=int(np.floor(np.median(sow.dt.day_of_year))) - 1)).date() if len(sow) else None),
                         "predicted": p, "predicted_doy": doy(p) if p is not None else np.nan,
                         "error_days": (doy(p) - med_doy) if p is not None else np.nan,
                         "predicted_with_b2_temperature_file": alt.get(code) if alt else None,
                         "temperature_file_effect_days": ((p - alt[code]).days if (alt and p and alt.get(code)) else np.nan)})
    return pd.DataFrame(rows)


def summarise(err: pd.DataFrame, col: str = "error_days") -> dict:
    out = {}
    for subset in ("independent_1992_2004", "b2_heldout_2018_2024_2025", "b2_calibration_years_in_sample", "all"):
        s = err if subset == "all" else err[err["subset"] == subset]
        out[subset] = {stage: error_stats(s.loc[s["stage"] == stage, col].to_numpy()) for stage in TARGETS}
    return out


def skill(err: pd.DataFrame) -> dict:
    out = {}
    for subset in ("independent_1992_2004", "b2_heldout_2018_2024_2025", "all"):
        s = err if subset == "all" else err[err["subset"] == subset]
        out[subset] = {}
        for stage in TARGETS:
            m = s.loc[s["stage"] == stage, ["error_days", "climatology_error_days"]].dropna()
            if m.empty:
                continue
            mae_m, mae_c = m["error_days"].abs().mean(), m["climatology_error_days"].abs().mean()
            out[subset][stage] = {"n": int(len(m)), "mae_model": float(mae_m), "mae_climatology_loyo": float(mae_c),
                                  "skill_score_1_minus_ratio": float(1 - mae_m / mae_c) if mae_c > 0 else None}
    return out


def plot(err: pd.DataFrame, prod: pd.DataFrame, path: Path) -> None:
    plt = plt_style()
    fig, axes = plt.subplots(2, 3, figsize=(14, 8.6))
    colors = {"independent_1992_2004": COLORS["blue"], "b2_heldout_2018_2024_2025": COLORS["orange"],
              "b2_calibration_years_in_sample": COLORS["muted"]}
    labels = {"independent_1992_2004": "1992-2004 (never used for calibration)",
              "b2_heldout_2018_2024_2025": "B2 held-out 2018/2024/2025",
              "b2_calibration_years_in_sample": "B2 calibration years (in-sample)"}
    names = {"gs31": "BBCH 31 stem elongation", "gs51": "BBCH 51 heading", "gs87": "BBCH 87 yellow ripeness"}
    for k, stage in enumerate(TARGETS):
        ax = axes[0, k]
        s = err[err["stage"] == stage].dropna(subset=["error_days"])
        obs_doy = s["observed_doy"]
        pred_doy = obs_doy + s["error_days"]
        for sub in ("b2_calibration_years_in_sample", "independent_1992_2004", "b2_heldout_2018_2024_2025"):
            m = s["subset"] == sub
            ax.scatter(obs_doy[m], pred_doy[m], s=12, color=colors[sub], label=labels[sub], alpha=0.8, zorder=3)
        lo, hi = float(min(obs_doy.min(), pred_doy.min())) - 5, float(max(obs_doy.max(), pred_doy.max())) + 5
        ax.plot([lo, hi], [lo, hi], color=COLORS["ink2"], lw=1, ls="--")
        ax.set_xlim(lo, hi)
        ax.set_ylim(lo, hi)
        ind = s[s["subset"] == "independent_1992_2004"]["error_days"]
        ax.set_title(f"{names[stage]} - station mode\nindependent 1992-2004: MAE {ind.abs().mean():.1f} d, "
                     f"bias {ind.mean():+.1f} d (n={ind.size})")
        ax.set_xlabel("observed day of year (DWD, station)")
        ax.set_ylabel("predicted day of year (observed sowing)")
        if k == 0:
            ax.legend(loc="upper left", fontsize=7)
    for k, stage in enumerate(TARGETS):
        ax = axes[1, k]
        s = prod[prod["stage"] == stage].sort_values("harvest_year")
        od = s["observed_median_doy"]
        pdy = s["predicted_doy"]
        ax.plot(s["harvest_year"], od, color=COLORS["ink2"], lw=2, marker="o", ms=4, label="observed median (stations <= 40 km)")
        ax.plot(s["harvest_year"], pdy, color=COLORS["blue"], lw=2, marker="s", ms=4, label="AgroDuet demo field (sowing 8 Oct)")
        for y0, y1 in ((2004.5, 2023.5),):
            ax.axvspan(y0, y1, color=COLORS["grid"], alpha=0.5, lw=0)
        e = s["error_days"]
        ax.set_title(f"{names[stage]} - product mode\nall years MAE {e.abs().mean():.1f} d, bias {e.mean():+.1f} d "
                     f"(n={e.notna().sum()}); grey: B2 calibration years")
        ax.set_xlabel("harvest year")
        ax.set_ylabel("day of year")
        if k == 0:
            ax.legend(loc="lower left", fontsize=7)
    fig.suptitle("S3 phenology: AgroDuet thermal-time model vs. DWD phenological observations, winter wheat, "
                 "stations <= 40 km of DLG Bernburg", fontsize=11, fontweight="bold")
    fig.tight_layout(rect=(0, 0, 1, 0.96))
    fig.savefig(path, dpi=130)
    plt.close(fig)


def main() -> dict:
    setup_stdout()
    temps = pd.read_csv(FIXTURES / "weather_daily_dlg.csv", index_col=0, parse_dates=True)[["tmin", "tmax", "tmean"]]
    temps_b2 = pd.read_csv(FIXTURES / "disease_dlg_daily_temp_2004_2025.csv", index_col=0, parse_dates=True)
    wide, stations, prov = observations(RADIUS_KM)
    err = station_mode(wide, temps)
    prod = product_mode(wide, temps, temps_b2)
    wide50, stations50, _ = observations(RADIUS_ALT_KM)
    err50 = station_mode(wide50, temps)
    common = temps[["tmean"]].join(temps_b2[["tmean"]].rename(columns={"tmean": "tmean_b2"}), how="inner")
    dt = common["tmean"] - common["tmean_b2"]
    err.to_csv(OUT_CSV, index=False)
    plot(err, prod, OUT_PNG)
    result = {
        **header(SCRIPT, "S3 phenology check vs. DWD phenological observations (winter wheat, Bernburg region)"),
        "data": {"observations": "DWD phenology annual reporters, winter wheat (object 202), phases 10/12/15/18/21",
                 "radius_km": RADIUS_KM, "harvest_years": [1992, 2025],
                 "temperature": fixture_info("weather_daily_dlg.csv"),
                 "temperature_b2_calibration_file": fixture_info("disease_dlg_daily_temp_2004_2025.csv"),
                 "stations": {int(k): v for k, v in stations.round(2).to_dict(orient="index").items()},
                 "n_stations": int(len(stations)), **prov},
        "phase_mapping": {"gs31": "DWD 15 Schossen Beginn = BBCH 31", "gs51": "DWD 18 Aehrenschieben Beginn = BBCH 51",
                          "gs87": "DWD 21 Gelbreife Beginn = BBCH 87"},
        "model": {"function": "agroduet.disease.phenology.simulate (method pvtt, operational CALIBRATED parameters)",
                  "parameters": {k: getattr(ph.get_params("winter_wheat"), k) for k in ("gs31", "gs51", "gdd51_gs75", "gdd51_gs87")}},
        "independence_note": ("B2 calibrated the thresholds on these DWD stations, harvest years 2005-2023 except 2018 "
                              "(in-sample). Out-of-sample: 1992-2004 (not in B2's data) and 2018/2024/2025 (held out by B2)."),
        "station_mode": {"n_station_seasons": int(err[["station_id", "harvest_year"]].drop_duplicates().shape[0]),
                         "errors_pred_minus_obs_days": summarise(err),
                         "climatology_baseline_skill": skill(err),
                         "radius_50km_for_comparison": summarise(err50)},
        "product_mode": {"field": FIELD_ID, "sowing": "8 Oct (config), site latitude",
                         "errors_pred_minus_obs_median_days": summarise(prod),
                         "observed_sowing_median_doy_mean": float(pd.to_datetime(prod.drop_duplicates("harvest_year")["observed_sowing_median"].dropna()).dt.day_of_year.mean()),
                         "per_year": prod.to_dict(orient="records")},
        "temperature_input_sensitivity": {
            "tmean_engine_minus_b2_file": {"n_days": int(dt.size), "mean": float(dt.mean()), "mean_abs": float(dt.abs().mean()),
                                           "max_abs": float(dt.abs().max()),
                                           "mean_2004_2016": float(dt.loc[:"2016-12-31"].mean()),
                                           "mean_2017_2025": float(dt.loc["2017-01-01":].mean())},
            "note": ("B2's calibration temperature file was requested without models=era5_seamless (Open-Meteo default "
                     "best_match) and with timezone Europe/Berlin (DST), whereas the engine uses era5_seamless in fixed "
                     "UTC+1 (agroduet.data.weather)."),
            "predicted_date_effect_days_product_mode": {stage: error_stats(prod.loc[prod["stage"] == stage, "temperature_file_effect_days"].to_numpy())
                                                        for stage in TARGETS}},
        "errors_file": rel(OUT_CSV),
        "figure": rel(OUT_PNG),
    }
    write_json(OUT_JSON, result)
    return result


if __name__ == "__main__":
    res = main()
    sm = res["station_mode"]["errors_pred_minus_obs_days"]
    for subset, block in sm.items():
        print(subset, {k: (v["n"], None if v["mae"] is None else round(v["mae"], 1), None if v["bias"] is None else round(v["bias"], 1))
                       for k, v in block.items()})
    print("skill:", res["station_mode"]["climatology_baseline_skill"])
    pm = res["product_mode"]["errors_pred_minus_obs_median_days"]
    for subset, block in pm.items():
        print("product", subset, {k: (v["n"], None if v["mae"] is None else round(v["mae"], 1), None if v["bias"] is None else round(v["bias"], 1))
                                  for k, v in block.items()})
    print("temperature:", res["temperature_input_sensitivity"]["tmean_engine_minus_b2_file"])
    print("temperature effect:", res["temperature_input_sensitivity"]["predicted_date_effect_days_product_mode"])
    print("written:", rel(OUT_JSON))
