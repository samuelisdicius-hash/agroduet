# SPDX-License-Identifier: Apache-2.0
"""S4 - Disease-risk plausibility check (septoria and yellow rust, winter wheat, DLG site, 2015-2025).

THIS IS A PLAUSIBILITY CHECK, NOT A FIELD VALIDATION. No disease observations from the DLG plots exist
yet; the B2 rules are transparent literature-based infection-condition heuristics (not the NOSTRADAMUS M4
model). The check asks whether the seasonal risk indices rank the years in a way that is consistent with
(a) the weather that drives them and (b) the few documented disease-pressure statements that could be
retrieved (all from the Saxon plant-protection service LfULG, ``reference_disease_years.json``).

Method (exactly the product's own series, :func:`agroduet.engine.timeseries.field_timeseries` path):
demo field dlg-ww-01 (winter wheat, sowing 8 Oct of the previous year), hourly ERA5 weather of the site
(Open-Meteo era5_seamless, local cache) from 2 March, growth stage from B2's phenology, daily B2 rule
scores (0..1) for 1 April - 30 June. Seasonal indices per disease: mean daily score, number of days with
score >= 0.35 (moderate+) and >= 0.65 (high), number of modelled infection events. A sample of days is
re-computed through the risk-card path (``disease_risks`` with the engine's 30-day hourly window and the
observed next 3 days as proxy forecast) to quantify how far card scores and season series differ.

Run from ``prototype/``: ``.venv/Scripts/python.exe validation/science/disease_plausibility.py``
(hourly weather from ``config.CACHE_DIR``; network only if the cache is missing). Writes
``validation/results/science_disease_plausibility.json``, ``science_disease_seasons.csv`` and ``.png``.
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from _common import (COLORS, FIXTURES, RESULTS, config, fixture_info, header, pearson, plt_style, rel,
                     setup_stdout, spearman, write_json)
from agroduet.data import weather
from agroduet.disease import rules
from agroduet.engine import fusion, timeseries

SCRIPT = "validation/science/disease_plausibility.py"
OUT_JSON = RESULTS / "science_disease_plausibility.json"
OUT_CSV = RESULTS / "science_disease_seasons.csv"
OUT_PNG = RESULTS / "science_disease_plausibility.png"
REFERENCE_FILE = Path(__file__).resolve().parent / "reference_disease_years.json"

FIELD_ID = "dlg-ww-01"
YEARS = tuple(range(2015, 2026))
DISEASES = ("septoria_tritici", "yellow_rust")
LOW, HIGH = rules.LEVEL_THRESHOLDS
CARD_SAMPLE_DAYS = ((4, 15), (5, 1), (5, 15), (6, 1), (6, 15))
TODAY = date(2026, 11, 30)


def season(y: int) -> tuple[date, date]:
    return date(y, 4, 1), date(y, 6, 30)


def run_year(field, daily: pd.DataFrame, y: int) -> tuple[dict, dict[str, pd.DataFrame], list[dict]]:
    start, end = season(y)
    lat, lon = fusion.weather_point(field)
    spin = start - timedelta(days=timeseries.HOURLY_SPINUP_DAYS)
    hourly = weather.get_hourly(lat, lon, spin, end + timedelta(days=4), fill_recent=False)
    d = daily[daily.index <= pd.Timestamp(end)]
    z = timeseries._zadoks_series(field, d, spin, end)
    frames = rules.daily_risk_series(field.crop, hourly[hourly.index < pd.Timestamp(end) + pd.Timedelta(days=1)],
                                     d, z.dropna().astype(int))
    ts = timeseries.field_timeseries(field, start, end, daily=daily, hourly=hourly[hourly.index < pd.Timestamp(end) + pd.Timedelta(days=1)],
                                     today_override=TODAY)
    idx = pd.date_range(start, end, freq="D")
    row: dict = {"year": y}
    consistency = 0.0
    for dis in DISEASES:
        f = frames[dis].reindex(idx)
        s = f["score"].astype(float)
        api = pd.Series(ts["disease"][dis], index=idx, dtype=float)
        consistency = max(consistency, float((api - s.round(3)).abs().max()))
        row.update({f"{dis}_mean_score": float(s.mean()), f"{dis}_max_score": float(s.max()),
                    f"{dis}_days_moderate_plus": int((s >= LOW).sum()), f"{dis}_days_high": int((s >= HIGH).sum()),
                    f"{dis}_infection_events": int(f["infection_event"].astype(bool).sum())})
    dd = daily.loc[pd.Timestamp(start):pd.Timestamp(end)]
    hh = hourly.loc[pd.Timestamp(start):pd.Timestamp(end) + pd.Timedelta(hours=23)]
    row.update({"precip_apr_jun_mm": float(dd["precip"].sum()), "rain_days_ge1mm": int((dd["precip"] >= 1).sum()),
                "tmean_apr_jun_c": float(dd["tmean"].mean()), "leaf_wet_hours_apr_jun": float(hh["leaf_wet"].sum()),
                "rh_mean_apr_jun": float(hh["rh"].mean()), "zadoks_apr1": int(z.loc[pd.Timestamp(start)]),
                "zadoks_jun30": int(z.loc[pd.Timestamp(end)]), "api_series_max_abs_diff": consistency,
                "hourly_origins": json.dumps(hourly.attrs.get("origins", {}))})
    # risk-card path on sample days (engine: 30 days hourly history + observed next 3 days as forecast)
    checks = []
    for (m, dday) in CARD_SAMPLE_DAYS:
        on = date(y, m, dday)
        on_ts = pd.Timestamp(on)
        h_hist = hourly[(hourly.index >= on_ts - pd.Timedelta(days=fusion.HOURLY_LOOKBACK_DAYS)) & (hourly.index < on_ts + pd.Timedelta(days=1))]
        h_fc = hourly[(hourly.index >= on_ts + pd.Timedelta(days=1)) & (hourly.index < on_ts + pd.Timedelta(days=1 + fusion.FORECAST_DAYS_HOURLY))]
        risks = rules.disease_risks(field, on, h_hist, daily[daily.index <= on_ts], h_fc)
        for r in risks:
            if r.disease in DISEASES:
                checks.append({"date": str(on), "disease": r.disease, "card_score": r.score,
                               "season_series_score": float(frames[r.disease].loc[on_ts, "score"]),
                               "abs_diff": abs(r.score - float(frames[r.disease].loc[on_ts, "score"]))})
    return row, {dis: frames[dis].reindex(idx) for dis in DISEASES}, checks


def compare_with_references(seasons: pd.DataFrame) -> list[dict]:
    """Qualitative comparison: documented 'low' should sit at or below, 'high'/'elevated' at or above the
    2015-2025 median of the AgroDuet seasonal mean score; other statements are listed without a verdict."""
    ref = json.loads(REFERENCE_FILE.read_text(encoding="utf-8"))
    out = []
    for src in ref["sources"]:
        for st in src["statements"]:
            col = f"{st['disease']}_mean_score"
            med = float(seasons[col].median())
            for y in st["years"]:
                if y not in seasons.index:
                    continue
                val = float(seasons.loc[y, col])
                rank = int(seasons[col].rank(ascending=False).loc[y])
                if st["pressure"] in ("low", "low-moderate"):
                    verdict = "consistent" if val <= med else "not consistent"
                elif st["pressure"] in ("high", "elevated"):
                    verdict = "consistent" if val >= med else "not consistent"
                else:
                    verdict = "not scored (statement not directional)"
                out.append({"source": src["id"], "year": y, "disease": st["disease"], "documented": st["pressure"],
                            "agroduet_mean_score": val, "agroduet_rank_of_11": rank, "median_2015_2025": med,
                            "verdict": verdict})
    return out


def plot(seasons: pd.DataFrame, daily_frames: dict, refs: list[dict], path: Path) -> None:
    plt = plt_style()
    fig, axes = plt.subplots(2, 2, figsize=(13, 8.6))
    for k, (dis, color, name) in enumerate((("septoria_tritici", COLORS["blue"], "Septoria tritici blotch"),
                                             ("yellow_rust", COLORS["orange"], "Yellow rust"))):
        ax = axes[0, k]
        vals = seasons[f"{dis}_mean_score"]
        ax.bar(seasons.index, vals, color=color, width=0.75)
        ax.axhline(vals.median(), color=COLORS["ink2"], lw=1, ls="--")
        ax.text(seasons.index[0] - 0.45, vals.median(), " median", va="bottom", fontsize=7, color=COLORS["ink2"])
        for r in refs:
            if r["disease"] != dis:
                continue
            mk = {"consistent": ("o", COLORS["green"]), "not consistent": ("X", COLORS["red"])}.get(r["verdict"], ("s", COLORS["muted"]))
            ax.scatter([r["year"]], [vals.loc[r["year"]] + 0.02], marker=mk[0], color=mk[1], s=40, zorder=3)
        for y, v in vals.items():
            ax.text(y, v / 2, f"{int(seasons.loc[y, f'{dis}_days_high'])}", ha="center", va="center", fontsize=7, color="#ffffff")
        ax.set_ylabel("mean daily risk score, 1 Apr - 30 Jun")
        ax.set_title(f"{name}: seasonal index (numbers in bars = days 'high')\n"
                     f"markers vs. LfULG statements: o consistent, X not consistent, square = not scored")
        ax.set_xticks(list(seasons.index))
        ax.tick_params(axis="x", labelrotation=45)
    ax = axes[1, 0]
    hi_y = int(seasons["septoria_tritici_mean_score"].idxmax())
    lo_y = int(seasons["septoria_tritici_mean_score"].idxmin())
    for y, color in ((hi_y, COLORS["blue"]), (lo_y, COLORS["yellow"])):
        f = daily_frames[y]["septoria_tritici"]
        ax.plot(f.index.day_of_year, f["score"], color=color, lw=2, label=f"{y} septoria")
        g = daily_frames[y]["yellow_rust"]
        ax.plot(g.index.day_of_year, g["score"], color=color, lw=1, ls="--", label=f"{y} yellow rust")
    ax.axhline(LOW, color=COLORS["muted"], lw=0.8, ls=":")
    ax.axhline(HIGH, color=COLORS["muted"], lw=0.8, ls=":")
    ax.set_xlabel("day of year (1 Apr = 91)")
    ax.set_ylabel("daily risk score (0..1)")
    ax.set_title("Daily scores in the highest- and lowest-septoria season")
    ax.legend(fontsize=7)
    ax = axes[1, 1]
    ax.scatter(seasons["precip_apr_jun_mm"], seasons["septoria_tritici_mean_score"], color=COLORS["blue"], s=30, label="septoria", zorder=3)
    ax.scatter(seasons["precip_apr_jun_mm"], seasons["yellow_rust_mean_score"], color=COLORS["orange"], s=30, marker="s", label="yellow rust", zorder=3)
    for y, r in seasons.iterrows():
        ax.annotate(str(y), (r["precip_apr_jun_mm"], r["septoria_tritici_mean_score"]), fontsize=7, color=COLORS["ink2"],
                    xytext=(3, 3), textcoords="offset points")
    rho = spearman(seasons["precip_apr_jun_mm"], seasons["septoria_tritici_mean_score"])
    ax.set_xlabel("ERA5 precipitation 1 Apr - 30 Jun (mm)")
    ax.set_ylabel("seasonal mean risk score")
    ax.set_title(f"Driver check: septoria index vs. spring rainfall (Spearman rho = {rho['rho']:.2f}, n = {rho['n']})")
    ax.legend(fontsize=7)
    fig.suptitle("S4 disease-risk PLAUSIBILITY check (not field validation): B2 rules, winter wheat dlg-ww-01, 2015-2025",
                 fontsize=11, fontweight="bold")
    fig.tight_layout(rect=(0, 0, 1, 0.96))
    fig.savefig(path, dpi=130)
    plt.close(fig)


def main() -> dict:
    setup_stdout()
    field = config.FIELDS[FIELD_ID]
    daily = pd.read_csv(FIXTURES / "weather_daily_dlg.csv", index_col=0, parse_dates=True)
    daily.index.name = "date"
    rows, frames, checks = [], {}, []
    for y in YEARS:
        row, fr, ch = run_year(field, daily, y)
        rows.append(row)
        frames[y] = fr
        checks.extend(ch)
    seasons = pd.DataFrame(rows).set_index("year")
    for dis in DISEASES:
        seasons[f"{dis}_rank"] = seasons[f"{dis}_mean_score"].rank(ascending=False, method="min").astype(int)
    refs = compare_with_references(seasons)
    seasons.to_csv(OUT_CSV, float_format="%.4g")
    plot(seasons, frames, refs, OUT_PNG)
    ch = pd.DataFrame(checks)
    scored = [r for r in refs if r["verdict"] in ("consistent", "not consistent")]
    result = {
        **header(SCRIPT, "S4 plausibility of seasonal septoria / yellow-rust risk at DLG 2015-2025 (NOT field validation)"),
        "status": "plausibility check against weather drivers and a few documented statements; not a validation of "
                  "infection or yield-loss predictions (no DLG disease observations available yet)",
        "data": {"field": FIELD_ID, "season": "1 Apr - 30 Jun", "years": [YEARS[0], YEARS[-1]],
                 "daily_weather": fixture_info("weather_daily_dlg.csv"),
                 "hourly_weather": "ERA5 via Open-Meteo (era5_seamless), site grid cell, agroduet.data.weather cache",
                 "rules": "agroduet.disease.rules (B2, heuristics flagged in the module)"},
        "ranking": {dis: [int(y) for y in seasons[f"{dis}_mean_score"].sort_values(ascending=False).index] for dis in DISEASES},
        "seasons": seasons.drop(columns=["hourly_origins"]).reset_index().to_dict(orient="records"),
        "driver_correlations": {
            "septoria_mean_vs_precip_apr_jun": spearman(seasons["precip_apr_jun_mm"], seasons["septoria_tritici_mean_score"]),
            "septoria_mean_vs_rain_days": spearman(seasons["rain_days_ge1mm"], seasons["septoria_tritici_mean_score"]),
            "septoria_mean_vs_leaf_wet_hours": spearman(seasons["leaf_wet_hours_apr_jun"], seasons["septoria_tritici_mean_score"]),
            "yellow_rust_mean_vs_tmean": spearman(seasons["tmean_apr_jun_c"], seasons["yellow_rust_mean_score"]),
            "yellow_rust_mean_vs_leaf_wet_hours": spearman(seasons["leaf_wet_hours_apr_jun"], seasons["yellow_rust_mean_score"]),
            "septoria_vs_yellow_rust_mean": pearson(seasons["septoria_tritici_mean_score"], seasons["yellow_rust_mean_score"]),
        },
        "documented_statements_comparison": refs,
        "documented_summary": {"scored": len(scored), "consistent": sum(r["verdict"] == "consistent" for r in scored),
                               "not_consistent": [f"{r['disease']} {r['year']}" for r in scored if r["verdict"] == "not consistent"]},
        "reference_file": rel(REFERENCE_FILE),
        "consistency_checks": {
            "api_timeseries_vs_season_series_max_abs_diff": float(seasons["api_series_max_abs_diff"].max()),
            "risk_card_path_vs_season_series": {"n": int(len(ch)), "mean_abs_diff": float(ch["abs_diff"].mean()),
                                                "max_abs_diff": float(ch["abs_diff"].max()),
                                                "share_within_0.05": float((ch["abs_diff"] <= 0.05).mean())},
        },
        "per_year_file": rel(OUT_CSV),
        "figure": rel(OUT_PNG),
    }
    write_json(OUT_JSON, result)
    return result


if __name__ == "__main__":
    res = main()
    print("ranking:", res["ranking"])
    print("drivers:", {k: (v.get("rho", v.get("r")), v["n"]) for k, v in res["driver_correlations"].items()})
    print("documented:", res["documented_summary"])
    print("consistency:", res["consistency_checks"])
    print("written:", rel(OUT_JSON))
