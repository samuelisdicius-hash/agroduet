# SPDX-License-Identifier: Apache-2.0
"""S2 - Drought detection backtest at the DLG site (Bernburg-Strenzfeld), seasons 1991-2025.

AgroDuet side (exactly the engine's B1 indicators, ERA5 fixture ``tests/fixtures/weather_daily_dlg.csv``):
for every day 1 April - 31 July the CDI class of :func:`agroduet.drought.indicators.assess_drought` (10-day
persistence chain, SPI-1/SPI-3 calibrated 1991-2020, root-zone soil-moisture percentile, no NDVI - the
Sentinel-2 archive starts in 2020) is computed with a fast replica (``_common.cdi_class_on``) whose
equivalence with ``assess_drought`` is verified on sample days (``replica_check``). Per season: days in
watch / warning / alert, minimum and mean SPI-3, mean / minimum soil-moisture percentile, ERA5
precipitation, and the FAO-56 bucket of the demo field dlg-ww-01 (sowing 8 Oct, TAW 250 mm).

Decision rule, chosen before the first run of this script (NOT independently time-stamped: the
project had no version control at the time, so this cannot be checked by a third party): a season is an
AgroDuet "drought season" if the class is ``warning`` or ``alert`` on >= 30 days between 1 April and
31 July (= three CDI dekads). Other thresholds are reported as a sensitivity table, not used for tuning
(the table shows that a 45-day rule would have scored better against R1). Future validation protocols are
committed to version control before the analysis is run.

Independent references (none of them uses ERA5 or AgroDuet code):

* R1 - documented drought years (``reference_drought_years.json``; DWD reports, DACH-2019 abstract);
* R2 - DWD AMBAV soil moisture under winter cereals on loamy silt (0-60 cm, % nFK) simulated from the
  observations of DWD station 445 Bernburg/Saale (Nord), 0.9 km from the site: seasonal (Apr-Jul) mean;
  drought season = below the 20th percentile of the 1991-2020 seasonal means;
* R3 - DWD state-mean precipitation of Saxony-Anhalt, April-July sum; same 20th-percentile rule;
* R4 - official winter-wheat yields (Statistisches Landesamt Sachsen-Anhalt): state 1996-2025 and district
  Salzlandkreis 2006-2025, linearly detrended; correlation with the seasonal metrics and a yield-shortfall
  flag (detrended anomaly < -10 %).

Input check: ERA5 (Open-Meteo era5_seamless grid cell) versus the DWD rain gauge at Bernburg (station 445):
monthly / seasonal totals and SPI-3 computed with AgroDuet's own ``spi`` from both inputs.

Restricted data: the per-year yields of the Statistisches Landesamt Sachsen-Anhalt may be reused privately
but need the publisher's prior consent for publication (not obtained). They are therefore downloaded at run
time and written only to the local, git-ignored cache (``config.CACHE_DIR/science/...with_yields.csv``);
the committed per-season CSV and figure contain no yield values. Only aggregate results (correlation
coefficients, contingency counts and the list of years with a detrended shortfall below -10 %) are published.

Run from ``prototype/``: ``.venv/Scripts/python.exe validation/science/drought_backtest.py``
(network once for the DWD / StaLa downloads, then cache only). Writes
``validation/results/science_drought_backtest.json``, ``..._years.csv`` and ``.png``.
"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from _common import (COLORS, FIXTURES, RESULTS, ROOT, config, contingency, daily_cdi_classes, detrend_linear,
                     fixture_info, header, pearson, plt_style, rel, replica_check, setup_stdout, spearman,
                     write_json)
import sources
from agroduet.drought import indicators as ind
from agroduet.drought.spi import spi as agroduet_spi

SCRIPT = "validation/science/drought_backtest.py"
OUT_JSON = RESULTS / "science_drought_backtest.json"
OUT_CSV = RESULTS / "science_drought_backtest_years.csv"
OUT_PNG = RESULTS / "science_drought_backtest.png"
# per-season table WITH the restricted yield values: local cache only (git-ignored), never committed
PRIVATE_CSV = Path(config.CACHE_DIR) / "science" / "science_drought_backtest_years_with_yields.csv"
RESTRICTED_COLUMNS = ("yield_sachsen_anhalt_dt_ha", "yield_sachsen_anhalt_anom_rel",
                      "yield_salzlandkreis_dt_ha", "yield_salzlandkreis_anom_rel")
REFERENCE_FILE = Path(__file__).resolve().parent / "reference_drought_years.json"

FIELD_ID = "dlg-ww-01"
YEARS = tuple(range(1991, 2026))
SEASON = ((4, 1), (7, 31))
WA_DAYS_THRESHOLD = 30                     # decision rule chosen before the first run (see module docstring)
SENSITIVITY_THRESHOLDS = (1, 10, 20, 30, 45, 60)
REF_PERCENTILE = 20.0                      # objective references: below P20 of the 1991-2020 seasons
YIELD_SHORTFALL = -0.10                    # detrended relative yield anomaly below -10 %
CLIM = (1991, 2020)
CLASSES = ("normal", "watch", "warning", "alert", "partial_recovery", "recovery")
REPLICA_YEARS = (1992, 1996, 2003, 2006, 2011, 2015, 2018, 2019, 2020, 2022, 2025)
REPLICA_DAYS = ((4, 15), (5, 15), (6, 15), (7, 15))


def season_index(year: int) -> pd.DatetimeIndex:
    (m0, d0), (m1, d1) = SEASON
    return pd.date_range(date(year, m0, d0), date(year, m1, d1), freq="D")


def load_daily() -> pd.DataFrame:
    df = pd.read_csv(FIXTURES / "weather_daily_dlg.csv", index_col=0, parse_dates=True)
    df.index = pd.DatetimeIndex(df.index).normalize()
    df.index.name = "date"
    return df


def agroduet_seasons(daily: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """Daily table (Apr-Jul) and one row of seasonal metrics per year."""
    field = config.FIELDS[FIELD_ID]
    days = pd.DatetimeIndex(np.concatenate([season_index(y).to_numpy() for y in YEARS]))
    table = daily_cdi_classes(daily, days)
    sample = [pd.Timestamp(y, m, d) for y in REPLICA_YEARS for (m, d) in REPLICA_DAYS]
    check = replica_check(field, daily, table, sample)
    rows = []
    for y in YEARS:
        t = table.loc[season_index(y)]
        counts = t["cdi_class"].value_counts()
        sowing = date(y - 1, field.sowing_date.month, field.sowing_date.day)
        wb = ind.water_balance(daily, field.soil_field_capacity_mm, field.crop, sowing, end=date(y, 7, 31))
        wbs = wb.loc[season_index(y)]
        p = daily["precip"].loc[season_index(y)]
        rows.append({
            "year": y,
            **{f"days_{c}": int(counts.get(c, 0)) for c in CLASSES},
            "days_warning_or_alert": int(counts.get("warning", 0) + counts.get("alert", 0)),
            "days_watch_warning_alert": int(counts.get("watch", 0) + counts.get("warning", 0) + counts.get("alert", 0)),
            "spi3_min": float(t["spi_3"].min()), "spi3_mean": float(t["spi_3"].mean()),
            "spi1_min": float(t["spi_1"].min()),
            "sm_pct_mean": float(t["soil_moisture_percentile"].mean()),
            "sm_pct_min": float(t["soil_moisture_percentile"].min()),
            "era5_precip_apr_jul_mm": float(p.sum()),
            "bucket_max_depletion_mm": float(wbs["depletion_mm"].max()),
            "bucket_days_ks_below_1": int((wbs["ks"] < 1.0).sum()),
            "bucket_start": str(max(sowing, daily.index.min().date())),
        })
    seasons = pd.DataFrame(rows).set_index("year")
    seasons["agroduet_drought_season"] = seasons["days_warning_or_alert"] >= WA_DAYS_THRESHOLD
    return table, seasons, check


def references(seasons: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """R1-R4 per year plus provenance."""
    ref = json.loads(REFERENCE_FILE.read_text(encoding="utf-8"))
    broad: set[int] = set()
    strict: set[int] = set()
    for s in ref["sources"]:
        broad.update(s["years"])
        if s.get("names_central_germany"):
            strict.update(s["years"])
    out = pd.DataFrame(index=seasons.index)
    out["r1_documented"] = [y in broad for y in out.index]
    out["r1_documented_strict"] = [y in strict for y in out.index]
    prov: dict = {"r1": {"file": rel(REFERENCE_FILE), "years_broad": sorted(broad), "years_strict": sorted(strict),
                         "sources": [{k: s[k] for k in ("id", "publisher", "title", "date", "url", "years")}
                                     for s in ref["sources"]],
                         "considered_not_counted": ref.get("considered_not_counted", [])}}
    # R2 DWD AMBAV soil moisture at Bernburg
    soil = sources.dwd_soil_station()
    meta = sources.dwd_soil_station_meta()
    bfwl = pd.Series({y: float(soil.loc[season_index(y), "BFWL_AG"].mean()) for y in out.index})
    n_days = pd.Series({y: int(soil.loc[season_index(y), "BFWL_AG"].notna().sum()) for y in out.index})
    thr2 = float(np.percentile(bfwl.loc[CLIM[0]:CLIM[1]], REF_PERCENTILE))
    out["dwd_bfwl_mean_pct_nfk"] = bfwl
    out["r2_dwd_soil_drought"] = bfwl < thr2
    # R3 DWD state precipitation (Apr-Jul sum)
    rr = sources.dwd_regional_precip((4, 5, 6, 7))
    rsum = rr.sum(axis=1, min_count=4).reindex(out.index)
    thr3 = float(np.percentile(rsum.loc[CLIM[0]:CLIM[1]], REF_PERCENTILE))
    out["dwd_st_precip_apr_jul_mm"] = rsum
    out["r3_dwd_precip_drought"] = rsum < thr3
    # R4 official yields
    yields, yprov = sources.stala_winter_wheat_yields()
    for col in ("sachsen_anhalt", "salzlandkreis"):
        ys = yields[col].dropna()
        det = detrend_linear(ys.index.to_numpy(), ys.to_numpy())
        anom = pd.Series(det["anomaly_rel"], index=ys.index)
        out[f"yield_{col}_dt_ha"] = yields[col].reindex(out.index)
        out[f"yield_{col}_anom_rel"] = anom.reindex(out.index)
        prov[f"r4_trend_{col}"] = {"years": [int(ys.index.min()), int(ys.index.max())], "n": int(len(ys)),
                                    "slope_dt_ha_per_year": det["slope_per_year"]}
    out["r4_yield_shortfall_state"] = out["yield_sachsen_anhalt_anom_rel"] < YIELD_SHORTFALL
    prov["r2"] = {"station": meta, "variable": "BFWL_AG (% nFK, 0-60 cm, winter cereals, loamy silt)",
                  "days_per_season_min": int(n_days.min()), "threshold_p20_1991_2020": thr2,
                  "source": sources.provenance("derived_germany_soil_daily_historical_v2_445.txt.gz"),
                  "station_list": sources.provenance("derived_germany_soil_daily_historical_stations_list.txt")}
    prov["r3"] = {"region": "Sachsen-Anhalt (DWD regional area mean)", "months": [4, 5, 6, 7],
                  "threshold_p20_1991_2020_mm": thr3,
                  "files": [sources.provenance(f"regional_averages_rr_{m:02d}.txt") for m in (4, 5, 6, 7)]}
    prov["r4"] = yprov
    return out, prov


def era5_vs_station(daily: pd.DataFrame) -> tuple[dict, pd.DataFrame]:
    """ERA5 grid cell versus the DWD gauge Bernburg/Saale (Nord): totals and SPI-3."""
    kl = sources.dwd_daily_kl()
    st = kl["RSK"].loc["1991-01-01":"2025-12-31"]
    era = daily["precip"].loc["1991-01-01":"2025-12-31"]
    both = pd.concat({"era5": era, "station": st}, axis=1)
    complete_months = both.dropna().groupby(pd.Grouper(freq="MS")).size()
    monthly = both.groupby(pd.Grouper(freq="MS")).sum(min_count=1)
    days_in_month = monthly.index.days_in_month
    monthly = monthly[complete_months.reindex(monthly.index).fillna(0).to_numpy() == days_in_month]
    annual = both.dropna().groupby(both.dropna().index.year).sum()
    seasonal = pd.DataFrame({y: both.loc[season_index(y)].sum(min_count=100) for y in YEARS}).T
    spi_era = agroduet_spi(era, 90)
    spi_st = agroduet_spi(st, 90)
    sp = pd.concat({"era5": spi_era, "station": spi_st}, axis=1).dropna()
    clim = annual.loc[CLIM[0]:CLIM[1]]
    out = {
        "station": {"id": sources.DWD_STATION_BERNBURG, "file": kl.attrs.get("file"),
                    "provenance": sources.provenance(kl.attrs.get("file", "")),
                    "missing_days_1991_2025": int(st.isna().sum())},
        "annual_mean_1991_2020_mm": {"era5": float(clim["era5"].mean()), "station": float(clim["station"].mean())},
        "annual_bias_pct_1991_2020": float((clim["era5"].sum() / clim["station"].sum() - 1.0) * 100.0),
        "monthly_totals": {"n_months": int(len(monthly)), **pearson(monthly["era5"], monthly["station"]),
                           "mae_mm": float((monthly["era5"] - monthly["station"]).abs().mean())},
        "apr_jul_totals": {**pearson(seasonal["era5"], seasonal["station"]),
                           **{f"spearman_{k}": v for k, v in spearman(seasonal["era5"], seasonal["station"]).items()},
                           "mean_era5_mm": float(seasonal["era5"].mean()), "mean_station_mm": float(seasonal["station"].mean())},
        "spi3_daily": {"n_days": int(len(sp)), **pearson(sp["era5"], sp["station"]),
                       "mae": float((sp["era5"] - sp["station"]).abs().mean()),
                       "agreement_spi3_below_minus1": float(((sp["era5"] < -1) == (sp["station"] < -1)).mean()),
                       "days_below_minus1": {"era5": int((sp["era5"] < -1).sum()), "station": int((sp["station"] < -1).sum())},
                       "note": "both SPI-3 series computed with agroduet.drought.spi.spi (gamma, calibration 1991-2020); "
                               "the DWD daily total runs from morning to morning (observation-day convention) - "
                               "a <= 1 day shift that is negligible for 90-day sums"},
    }
    return out, seasonal


def verification(seasons: pd.DataFrame, refs: pd.DataFrame) -> dict:
    """Contingency scores and correlations."""
    df = seasons.join(refs)
    res: dict = {"decision_rule": f"days_warning_or_alert >= {WA_DAYS_THRESHOLD} (1 Apr - 31 Jul)",
                 "agroduet_drought_seasons": [int(y) for y in df.index[df["agroduet_drought_season"]]]}
    targets = {
        "R1_documented_broad": ("r1_documented", df.index),
        "R1_documented_strict": ("r1_documented_strict", df.index),
        "R2_dwd_soil_moisture_p20": ("r2_dwd_soil_drought", df.index),
        "R3_dwd_state_precip_p20": ("r3_dwd_precip_drought", df.index),
        "R4_yield_shortfall_state_1996_2025": ("r4_yield_shortfall_state", df.index[df["yield_sachsen_anhalt_anom_rel"].notna()]),
    }
    res["contingency_primary"] = {}
    res["sensitivity"] = {}
    for name, (col, idx) in targets.items():
        obs = df.loc[idx, col].astype(bool)
        res["contingency_primary"][name] = {"years_observed_yes": [int(y) for y in obs.index[obs]],
                                            **contingency(df.loc[idx, "agroduet_drought_season"], obs)}
        res["sensitivity"][name] = {
            str(th): {k: v for k, v in contingency(df.loc[idx, "days_warning_or_alert"] >= th, obs).items()
                      if k in ("hits", "false_alarms", "misses", "hit_rate_pod", "false_alarm_rate_pofd")}
            for th in SENSITIVITY_THRESHOLDS}
    flagged = df.index[df["agroduet_drought_season"]]
    fa_r1 = [y for y in flagged if not df.loc[y, "r1_documented"]]
    res["false_alarms_vs_R1_cross_check"] = {
        "years": [int(y) for y in fa_r1],
        "supported_by_R2_or_R3": [int(y) for y in fa_r1 if df.loc[y, "r2_dwd_soil_drought"] or df.loc[y, "r3_dwd_precip_drought"]],
        "supported_by_no_reference": [int(y) for y in fa_r1 if not (df.loc[y, "r2_dwd_soil_drought"] or df.loc[y, "r3_dwd_precip_drought"]
                                                                    or bool(df.loc[y, "r4_yield_shortfall_state"]))],
        "note": "R1 lists only documented years; an R1 false alarm can still be a real dry season (checked against R2/R3/R4)",
    }
    metrics = ("days_warning_or_alert", "days_watch_warning_alert", "spi3_min", "spi3_mean", "sm_pct_mean",
               "bucket_max_depletion_mm", "era5_precip_apr_jul_mm")
    res["spearman_vs_dwd_soil_bfwl"] = {m: spearman(df[m], df["dwd_bfwl_mean_pct_nfk"]) for m in metrics}
    res["spearman_vs_dwd_state_precip"] = {m: spearman(df[m], df["dwd_st_precip_apr_jul_mm"]) for m in metrics}
    res["pearson_sm_pct_mean_vs_dwd_bfwl"] = pearson(df["sm_pct_mean"], df["dwd_bfwl_mean_pct_nfk"])
    ycorr: dict = {}
    for col, label in (("yield_sachsen_anhalt_anom_rel", "state_1996_2025"), ("yield_salzlandkreis_anom_rel", "salzlandkreis_2006_2025")):
        ycorr[label] = {m: {"pearson": pearson(df[m], df[col]), "spearman": spearman(df[m], df[col])}
                        for m in metrics + ("dwd_bfwl_mean_pct_nfk", "dwd_st_precip_apr_jul_mm")}
    res["yield_anomaly_correlations"] = ycorr
    # sensitivity: raw (not detrended) yields - the linear trend of the district series (2006-2025) is
    # itself pulled down by the 2018-2022 drought cluster, so detrending can remove part of the signal
    res["yield_raw_spearman_sensitivity"] = {
        label: {m: spearman(df[m], df[col]) for m in ("days_warning_or_alert", "sm_pct_mean", "dwd_bfwl_mean_pct_nfk",
                                                       "dwd_st_precip_apr_jul_mm")}
        for col, label in (("yield_sachsen_anhalt_dt_ha", "state_1996_2025"), ("yield_salzlandkreis_dt_ha", "salzlandkreis_2006_2025"))}
    return res


def plot(df: pd.DataFrame, seasonal_pr: pd.DataFrame, path: Path, ver: dict) -> None:
    plt = plt_style()
    fig, axes = plt.subplots(2, 2, figsize=(13, 9.4))
    ax = axes[0, 0]
    yrs = df.index.to_numpy()
    bottom = np.zeros(len(yrs))
    for c in ("watch", "warning", "alert"):
        vals = df[f"days_{c}"].to_numpy()
        ax.bar(yrs, vals, bottom=bottom, color=COLORS[c], width=0.78, label=f"days in '{c}'",
               edgecolor=COLORS["surface"], linewidth=0.6)
        bottom += vals
    ax.axhline(WA_DAYS_THRESHOLD, color=COLORS["ink2"], lw=1, ls="--")
    ax.text(yrs[0] - 0.4, WA_DAYS_THRESHOLD + 2, f"rule: warning+alert >= {WA_DAYS_THRESHOLD} d", color=COLORS["ink2"], fontsize=7)
    top = max(122, bottom.max()) + 6
    for k, (col, marker, color, label) in enumerate((
            ("r1_documented", "D", COLORS["ink"], "R1 documented drought year"),
            ("r2_dwd_soil_drought", "v", COLORS["blue"], "R2 DWD soil moisture < P20"),
            ("r3_dwd_precip_drought", "o", COLORS["aqua"], "R3 DWD state precip. < P20"))):
        sel = df[col].astype(bool).to_numpy()
        ax.scatter(yrs[sel], np.full(sel.sum(), top + 9 * k), marker=marker, s=28, color=color, label=label, zorder=3)
    ax.set_ylim(0, top + 24)
    ax.set_xlim(yrs[0] - 0.8, yrs[-1] + 0.8)
    ax.set_ylabel("days, 1 Apr - 31 Jul (122 d)")
    ax.set_title("AgroDuet CDI classes per season (ERA5, DLG grid cell) vs. independent references")
    ax.text(yrs[-1] + 0.6, top - 14, "no 'alert' days: alert needs a vegetation\nanomaly (no Sentinel-2 before 2020)",
            ha="right", va="top", fontsize=7, color=COLORS["ink2"])
    ax.legend(ncol=3, loc="upper center", bbox_to_anchor=(0.5, -0.07))

    ax = axes[0, 1]
    ax.scatter(df["dwd_bfwl_mean_pct_nfk"], df["sm_pct_mean"], s=30, color=COLORS["blue"], zorder=3)
    for y, r in df.iterrows():
        if r["r1_documented"] or r["r2_dwd_soil_drought"] or r["agroduet_drought_season"]:
            ax.annotate(str(y), (r["dwd_bfwl_mean_pct_nfk"], r["sm_pct_mean"]), fontsize=7, color=COLORS["ink2"],
                        xytext=(3, 3), textcoords="offset points")
    rho = spearman(df["sm_pct_mean"], df["dwd_bfwl_mean_pct_nfk"])
    ax.set_xlabel("DWD AMBAV soil moisture, winter cereals / loamy silt, Apr-Jul mean (% nFK) - station Bernburg")
    ax.set_ylabel("AgroDuet root-zone soil-moisture percentile, Apr-Jul mean")
    ax.set_title(f"Soil moisture: AgroDuet (ERA5-Land) vs. DWD AMBAV  (Spearman rho = {rho['rho']:.2f}, n = {rho['n']})")

    # Aggregate statistics only: the per-year official yields are restricted (see module docstring)
    ax = axes[1, 0]
    labels = {"days_warning_or_alert": "AgroDuet days in warning/alert", "days_watch_warning_alert":
              "AgroDuet days in watch/warning/alert", "sm_pct_mean": "AgroDuet soil-moisture percentile (mean)",
              "spi3_mean": "AgroDuet SPI-3 (mean)", "era5_precip_apr_jul_mm": "ERA5 precipitation Apr-Jul",
              "dwd_bfwl_mean_pct_nfk": "DWD soil moisture (AMBAV)", "dwd_st_precip_apr_jul_mm": "DWD precipitation"}
    corr = ver["yield_anomaly_correlations"]["state_1996_2025"]
    names = [m for m in labels if m in corr]
    rhos = [corr[m]["spearman"]["rho"] for m in names]
    colors = [COLORS["orange"] if m.startswith(("days", "sm_", "spi3", "era5")) else COLORS["blue"] for m in names]
    ax.barh(range(len(names)), rhos, color=colors, height=0.6)
    for i, m in enumerate(names):
        s = corr[m]["spearman"]
        ax.text(rhos[i] + (0.02 if rhos[i] >= 0 else -0.02), i, f"{s['rho']:.2f} (p = {s['p']:.3f}, n = {s['n']})",
                va="center", ha="left" if rhos[i] >= 0 else "right", fontsize=7, color=COLORS["ink2"])
    ax.set_yticks(range(len(names)))
    ax.set_yticklabels([labels[m] for m in names], fontsize=8)
    ax.axvline(0, color=COLORS["axis"], lw=1)
    ax.set_xlim(-1, 1)
    ax.set_xlabel("Spearman rho with the detrended winter-wheat yield anomaly, Saxony-Anhalt 1996-2025")
    ax.set_title("Seasonal metrics vs. official yields: aggregate correlations only\n"
                 "(per-year yields of StaLa Sachsen-Anhalt not shown: publication needs the publisher's consent)",
                 fontsize=9)

    ax = axes[1, 1]
    ax.scatter(seasonal_pr["station"], seasonal_pr["era5"], s=30, color=COLORS["violet"], zorder=3)
    lim = [0, float(np.nanmax(seasonal_pr.to_numpy())) * 1.08]
    ax.plot(lim, lim, color=COLORS["muted"], lw=1, ls="--")
    ax.set_xlim(lim)
    ax.set_ylim(lim)
    ax.set_xlabel("DWD rain gauge Bernburg/Saale (Nord), 1 Apr - 31 Jul (mm)")
    ax.set_ylabel("ERA5 grid cell (Open-Meteo era5_seamless), 1 Apr - 31 Jul (mm)")
    pr = pearson(seasonal_pr["era5"], seasonal_pr["station"])
    ax.set_title(f"Input check: seasonal precipitation ERA5 vs. gauge  (r = {pr['r']:.2f}, n = {pr['n']})")
    fig.suptitle("S2 drought backtest, DLG Bernburg-Strenzfeld 1991-2025 (lab validation, TRL 4)", fontsize=11,
                 fontweight="bold", color=COLORS["ink"])
    fig.tight_layout(rect=(0, 0, 1, 0.97))
    fig.savefig(path, dpi=130)
    plt.close(fig)


def main() -> dict:
    setup_stdout()
    daily = load_daily()
    table, seasons, check = agroduet_seasons(daily)
    refs, prov = references(seasons)
    input_check, seasonal_pr = era5_vs_station(daily)
    ver = verification(seasons, refs)
    df = seasons.join(refs)
    PRIVATE_CSV.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(PRIVATE_CSV, float_format="%.4g")                      # local only (restricted yields)
    df.drop(columns=[c for c in RESTRICTED_COLUMNS if c in df.columns]).to_csv(OUT_CSV, float_format="%.4g")
    plot(df, seasonal_pr, OUT_PNG, ver)
    result = {
        **header(SCRIPT, "S2 drought detection backtest at DLG Bernburg 1991-2025 vs. independent references"),
        "data": {"weather": fixture_info("weather_daily_dlg.csv"),
                 "weather_source": "ERA5 / ERA5-Land via Open-Meteo (era5_seamless), DLG grid cell 51.80 N 11.70 E",
                 "field": FIELD_ID, "season": "1 Apr - 31 Jul", "years": [YEARS[0], YEARS[-1]],
                 "ndvi": "not used (Sentinel-2 archive of the Data Cube starts 2020)"},
        "method": {
            "agroduet_classes": "B1 indicators (SPI-1, SPI-3, root-zone soil-moisture percentile) and the EDO-CDI decision "
                                "table with B1's 10-day persistence chain, computed for every day by a replica of "
                                "assess_drought (verified below)",
            "decision_rule": f">= {WA_DAYS_THRESHOLD} days in warning or alert between 1 Apr and 31 Jul",
            "decision_rule_note": "chosen before the first run of this script; not independently time-stamped "
                                  "(no version control at the time); see the sensitivity table",
            "restricted_data": "per-year official yields (StaLa Sachsen-Anhalt) are not part of the committed "
                               "per-season CSV or figure (publication needs prior consent); they are written "
                               "to the local cache only: config.CACHE_DIR/science/" + PRIVATE_CSV.name,
            "references": {"R1": "documented drought years (see sources)",
                           "R2": f"DWD AMBAV soil moisture at Bernburg, Apr-Jul mean < P{REF_PERCENTILE:.0f} of 1991-2020",
                           "R3": f"DWD Saxony-Anhalt precipitation, Apr-Jul sum < P{REF_PERCENTILE:.0f} of 1991-2020",
                           "R4": f"official winter-wheat yield, linear detrend, anomaly < {YIELD_SHORTFALL:.0%}"},
            "caveat_1991": "1991 has no spin-up history before 1 Jan 1991 (SPI-3 from 31 Mar 1991, CDI chain from normal)",
        },
        "replica_check": check,
        "references": prov,
        "verification": ver,
        "input_check_era5_vs_gauge": input_check,
        "per_year_file": rel(OUT_CSV),
        "figure": rel(OUT_PNG),
    }
    write_json(OUT_JSON, result)
    return result


if __name__ == "__main__":
    res = main()
    v = res["verification"]
    print("replica:", {k: res["replica_check"][k] for k in ("n_days_checked", "class_identical", "indicators_within_rounding")})
    print("AgroDuet drought seasons:", v["agroduet_drought_seasons"])
    for name, c in v["contingency_primary"].items():
        print(f"{name:38s} obs={c['years_observed_yes']} POD={c['hit_rate_pod']} POFD={c['false_alarm_rate_pofd']} "
              f"FAR={c['false_alarm_ratio_far']}")
    print("SM pct vs DWD BFWL:", v["spearman_vs_dwd_soil_bfwl"]["sm_pct_mean"])
    print("yield (state) vs days W/A:", v["yield_anomaly_correlations"]["state_1996_2025"]["days_warning_or_alert"])
    print("ERA5 vs gauge:", {k: res["input_check_era5_vs_gauge"][k] for k in ("annual_mean_1991_2020_mm", "annual_bias_pct_1991_2020")})
    print("written:", rel(OUT_JSON), rel(OUT_CSV), rel(OUT_PNG))
