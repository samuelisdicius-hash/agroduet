# SPDX-License-Identifier: Apache-2.0
"""S5 - Cyprus digital-replication dry run: ach-wb-01 (ARI Acheleia, Paphos), seasons 2019/20 - 2024/25.

A DRY RUN, not a validation: nothing in AgroDuet has been calibrated for Cyprus (phenology thresholds come
from DWD stations near Bernburg; disease rules and drought thresholds are generic). The run documents how the
unchanged indicators, thresholds and rules behave in a Mediterranean rain regime and what has to be
recalibrated before the secondary site can be used.

Per season (1 Nov - 31 May, demo field: winter barley sown 20 Nov, TAW 150 mm, expected yield 2.8 t/ha):

* rain regime of the ERA5 grid cell (``tests/fixtures/weather_daily_ach.csv``) vs. the site description in
  ``config`` (420 mm/yr, 90 % Oct-Mar);
* drought: daily SPI-1 / SPI-3 (availability), root-zone soil-moisture percentile and CDI class (replica of
  ``assess_drought``, verified on sample days), FAO-56 bucket with B1's climate switch;
* phenology: predicted dates of GS31 / GS51 / GS87 (B2 model applied outside its calibration region);
* disease: B2 rule scores for net blotch, yellow rust, brown rust and powdery mildew (hourly ERA5, cache);
* engine: one replay risk card (:func:`agroduet.engine.fusion.build_risk_card`) on the 15th of every month.

Run from ``prototype/``: ``.venv/Scripts/python.exe validation/science/cyprus_dry_run.py``
Writes ``validation/results/science_cyprus_dry_run.json``, ``science_cyprus_seasons.csv`` and ``.png``.
"""
from __future__ import annotations

import logging
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from _common import (COLORS, FIXTURES, RESULTS, config, daily_cdi_classes, fixture_info, header, plt_style, rel,
                     replica_check, setup_stdout, write_json)
from agroduet.data import weather
from agroduet.disease import phenology as ph
from agroduet.disease import rules
from agroduet.drought import indicators as ind
from agroduet.engine import fusion

SCRIPT = "validation/science/cyprus_dry_run.py"
OUT_JSON = RESULTS / "science_cyprus_dry_run.json"
OUT_CSV = RESULTS / "science_cyprus_seasons.csv"
OUT_PNG = RESULTS / "science_cyprus_dry_run.png"

FIELD_ID = "ach-wb-01"
HARVEST_YEARS = tuple(range(2020, 2026))         # seasons 2019/20 .. 2024/25
CLASSES = ("normal", "watch", "warning", "alert", "partial_recovery", "recovery")
LOW, HIGH = rules.LEVEL_THRESHOLDS
TODAY = date(2026, 11, 30)


def season_days(hy: int) -> pd.DatetimeIndex:
    return pd.date_range(date(hy - 1, 11, 1), date(hy, 5, 31), freq="D")


def rain_regime(daily: pd.DataFrame) -> dict:
    p = daily["precip"]
    clim = p.loc["1991-01-01":"2020-12-31"]
    annual = clim.groupby(clim.index.year).sum()
    monthly = clim.groupby([clim.index.year, clim.index.month]).sum().groupby(level=1).mean()
    oct_mar = monthly.loc[[10, 11, 12, 1, 2, 3]].sum()
    hydro = {}
    for hy in HARVEST_YEARS:
        hp = p.loc[f"{hy - 1}-10-01":f"{hy}-09-30"]
        hydro[f"{hy - 1}/{str(hy)[2:]}"] = float(hp.sum())
    return {"era5_annual_mean_1991_2020_mm": float(annual.mean()), "era5_annual_sd_mm": float(annual.std()),
            "era5_oct_mar_share": float(oct_mar / monthly.sum()),
            "config_site_note": config.SITES["ari-acheleia"].notes,
            "era5_monthly_mean_1991_2020_mm": {int(m): float(v) for m, v in monthly.items()},
            "hydrological_year_totals_oct_sep_mm": hydro}


def disease_season(field, daily: pd.DataFrame, hy: int, sowing: date) -> tuple[dict, pd.DataFrame]:
    site = config.SITES[field.site_id]
    start, end = date(hy - 1, 11, 1), date(hy, 5, 31)
    hourly = weather.get_hourly(site.lat, site.lon, start - timedelta(days=30), end, fill_recent=False)
    z = ph.growth_stage_series(field.crop, sowing, daily[daily.index <= pd.Timestamp(end)], lat=site.lat)
    frames = rules.daily_risk_series(field.crop, hourly, None, z)
    idx = season_days(hy)
    out = {}
    for dis, f in frames.items():
        s = f["score"].reindex(idx).astype(float)
        out.update({f"{dis}_mean_score": float(s.mean()), f"{dis}_days_moderate_plus": int((s >= LOW).sum()),
                    f"{dis}_days_high": int((s >= HIGH).sum()),
                    f"{dis}_events": int(f["infection_event"].reindex(idx).fillna(False).astype(bool).sum())})
    return out, hourly


def cards(field, daily: pd.DataFrame, hourly_all: pd.DataFrame, hy: int) -> list[dict]:
    out = []
    months = [(hy - 1, 11), (hy - 1, 12), (hy, 1), (hy, 2), (hy, 3), (hy, 4), (hy, 5)]
    for (y, m) in months:
        on = date(y, m, 15)
        try:
            card = fusion.build_risk_card(field, on, daily_hist=daily, hourly_hist=hourly_all, today_override=TODAY)
        except Exception as exc:  # noqa: BLE001 - report, do not hide
            out.append({"date": str(on), "error": f"{type(exc).__name__}: {exc}"})
            continue
        out.append({"date": str(on), "overall": card.overall_level, "cdi_class": card.drought.cdi_class,
                    "zadoks": card.growth_stage.zadoks,
                    "diseases": {d.disease: round(d.score, 2) for d in card.diseases},
                    "recommendations": [f"{r.kind}:{r.target or ''}" + (f":{r.economic.decision}" if r.economic else "")
                                        for r in card.recommendations],
                    "fungicide_net_eur_ha": {r.target: r.economic.net_benefit_eur_ha for r in card.recommendations
                                             if r.economic is not None},
                    "limitations": sorted({lim for r in card.recommendations for lim in r.explanation.limitations})})
    return out


def plot(regime: dict, seasons: pd.DataFrame, path: Path) -> None:
    plt = plt_style()
    fig, axes = plt.subplots(1, 3, figsize=(15, 4.8))
    ax = axes[0]
    months = list(range(9, 13)) + list(range(1, 9))
    vals = [regime["era5_monthly_mean_1991_2020_mm"][m] for m in months]
    ax.bar(range(12), vals, color=COLORS["blue"], width=0.75)
    ax.set_xticks(range(12))
    ax.set_xticklabels(["S", "O", "N", "D", "J", "F", "M", "A", "M", "J", "J", "A"])
    ax.set_ylabel("mm per month (ERA5 grid cell, 1991-2020 mean)")
    ax.set_title(f"Rain regime: {regime['era5_annual_mean_1991_2020_mm']:.0f} mm/yr, "
                 f"{100 * regime['era5_oct_mar_share']:.0f} % Oct-Mar")
    ax = axes[1]
    x = np.arange(len(seasons))
    bottom = np.zeros(len(seasons))
    for c, color in (("watch", COLORS["watch"]), ("warning", COLORS["warning"]), ("alert", COLORS["alert"]),
                     ("partial_recovery", COLORS["aqua"]), ("recovery", COLORS["green"])):
        v = seasons[f"days_{c}"].to_numpy()
        ax.bar(x, v, bottom=bottom, color=color, width=0.7, label=c, edgecolor=COLORS["surface"], linewidth=0.6)
        bottom += v
    ax.set_xticks(x)
    ax.set_xticklabels(seasons["season"], rotation=0)
    ax.set_ylabel("days, 1 Nov - 31 May (213 d)")
    ax.set_title("AgroDuet CDI classes per season (unchanged thresholds)")
    ax.legend(fontsize=7, ncol=2)
    ax = axes[2]
    width = 0.2
    for k, (dis, color) in enumerate((("net_blotch", COLORS["violet"]), ("yellow_rust", COLORS["orange"]),
                                      ("brown_rust", COLORS["red"]), ("powdery_mildew", COLORS["blue"]))):
        ax.bar(x + (k - 1.5) * width, seasons[f"{dis}_days_moderate_plus"], width=width, color=color, label=dis)
    ax.set_xticks(x)
    ax.set_xticklabels(seasons["season"])
    ax.set_ylabel("days with risk score >= 0.35 (moderate+)")
    ax.set_title("B2 disease rules, winter barley (rules not calibrated for Cyprus)")
    ax.legend(fontsize=7)
    fig.suptitle("S5 Cyprus dry run: ach-wb-01, ARI Acheleia (Paphos), seasons 2019/20 - 2024/25 - NOT a validation",
                 fontsize=11, fontweight="bold")
    fig.tight_layout(rect=(0, 0, 1, 0.93))
    fig.savefig(path, dpi=130)
    plt.close(fig)


def main() -> dict:
    setup_stdout()
    logging.getLogger("agroduet").setLevel(logging.ERROR)   # B3 cache-only warnings (no EO cache for Cyprus)
    field = config.FIELDS[FIELD_ID]
    site = config.SITES[field.site_id]
    daily = pd.read_csv(FIXTURES / "weather_daily_ach.csv", index_col=0, parse_dates=True)
    daily.index.name = "date"
    daily.attrs["lat"] = site.lat
    days = pd.DatetimeIndex(np.concatenate([season_days(hy).to_numpy() for hy in HARVEST_YEARS]))
    table = daily_cdi_classes(daily, days)
    sample = [pd.Timestamp(hy - 1, 11, 15) + pd.Timedelta(days=30 * k) for hy in HARVEST_YEARS for k in range(0, 7, 2)]
    check = replica_check(field, daily, table, sample)
    regime = rain_regime(daily)
    climate = ind.detect_climate(daily)
    rows, card_rows = [], {}
    for hy in HARVEST_YEARS:
        idx = season_days(hy)
        t = table.loc[idx]
        counts = t["cdi_class"].value_counts()
        sowing = date(hy - 1, field.sowing_date.month, field.sowing_date.day)
        wb = ind.water_balance(daily, field.soil_field_capacity_mm, field.crop, sowing, end=date(hy, 5, 31))
        sim = ph.simulate(field.crop, sowing, daily, date(hy, 7, 31), lat=site.lat)
        sd = ph.stage_dates(sim, (31, 51, 87, 92))
        dis, hourly = disease_season(field, daily, hy, sowing)
        p = daily["precip"].loc[idx]
        rows.append({
            "season": f"{hy - 1}/{str(hy)[2:]}", "harvest_year": hy,
            **{f"days_{c}": int(counts.get(c, 0)) for c in CLASSES},
            "spi1_nan_share": float(t["spi_1"].isna().mean()), "spi3_nan_share": float(t["spi_3"].isna().mean()),
            "spi3_min": float(t["spi_3"].min()), "spi3_mean": float(t["spi_3"].mean()),
            "sm_pct_mean": float(t["soil_moisture_percentile"].mean()), "sm_pct_min": float(t["soil_moisture_percentile"].min()),
            "precip_nov_may_mm": float(p.sum()),
            "bucket_max_depletion_mm": float(wb["depletion_mm"].max()),
            "bucket_days_ks_below_1": int((wb["ks"] < 1.0).sum()),
            "bucket_climate": wb.attrs.get("climate"), "season_days_fao56": ind.crop_parameters(field.crop, wb.attrs.get("climate")).season_days,
            **{f"gs{k}_date": (str(v) if v else None) for k, v in sd.items()},
            **dis,
        })
        hourly_all = hourly
        card_rows[f"{hy - 1}/{str(hy)[2:]}"] = cards(field, daily, hourly_all, hy)
    seasons = pd.DataFrame(rows)
    seasons.to_csv(OUT_CSV, index=False, float_format="%.4g")
    plot(regime, seasons, OUT_PNG)
    all_cards = [c for v in card_rows.values() for c in v]
    ok_cards = [c for c in all_cards if "error" not in c]
    rec_kinds = Counter(r.split(":")[0] for c in ok_cards for r in c["recommendations"])
    lims = Counter(lim for c in ok_cards for lim in c["limitations"])
    result = {
        **header(SCRIPT, "S5 Cyprus digital-replication dry run (ach-wb-01, 2019/20-2024/25) - NOT a validation"),
        "data": {"daily_weather": fixture_info("weather_daily_ach.csv"),
                 "hourly_weather": "ERA5 via Open-Meteo (era5_seamless) at the site, agroduet.data.weather cache",
                 "field": FIELD_ID, "site": site.model_dump(), "crop": field.crop, "sowing": "20 Nov",
                 "taw_mm": field.soil_field_capacity_mm, "expected_yield_t_ha": field.expected_yield_t_ha},
        "rain_regime": regime,
        "b1_climate_switch": climate,
        "replica_check": check,
        "seasons": seasons.to_dict(orient="records"),
        "engine_cards_15th_of_month": card_rows,
        "engine_summary": {"cards": len(all_cards), "errors": len(all_cards) - len(ok_cards),
                           "overall_levels": dict(Counter(c["overall"] for c in ok_cards)),
                           "cdi_classes": dict(Counter(c["cdi_class"] for c in ok_cards)),
                           "recommendation_kinds": dict(rec_kinds),
                           "most_frequent_limitations": dict(lims.most_common(12))},
        "per_season_file": rel(OUT_CSV),
        "figure": rel(OUT_PNG),
    }
    write_json(OUT_JSON, result)
    return result


if __name__ == "__main__":
    res = main()
    print("rain:", {k: res["rain_regime"][k] for k in ("era5_annual_mean_1991_2020_mm", "era5_oct_mar_share")})
    print("replica:", {k: res["replica_check"][k] for k in ("n_days_checked", "class_identical", "indicators_within_rounding")})
    cols = ["season", "days_normal", "days_watch", "days_warning", "days_partial_recovery", "days_recovery", "spi3_nan_share",
            "precip_nov_may_mm", "gs31_date", "gs51_date", "gs87_date", "net_blotch_days_moderate_plus", "yellow_rust_days_moderate_plus"]
    print(pd.DataFrame(res["seasons"])[cols].to_string())
    print("engine:", res["engine_summary"])
    print("written:", rel(OUT_JSON))
