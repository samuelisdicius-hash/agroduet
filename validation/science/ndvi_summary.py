# SPDX-License-Identifier: Apache-2.0
"""S6 - Sentinel-2 NDVI time series of the demo field dlg-ww-01 (NOSTRADAMUS Germany Data Cube, s2_l2a).

Summarises the committed B3 fixture ``tests/fixtures/eo_ndvi_dlg-ww-01.csv`` (field-mean NDVI per
acquisition, SCL 4/5 mask, scenes with eo:cloud_cover <= 40 %) and its ``.meta.json``: number of scenes,
valid fraction, valid scenes per year and month, gaps, seasonal peak per year, the share of scenes for which
B1's leave-one-year-out NDVI anomaly can be computed, and the coverage facts that limit its use (the Data
Cube's s2_l2a collection covers 2020-01 to 2024-12, so the 2018 drought cannot be covered). dlg-wb-01 is
summarised the same way for comparison.

Caveat (from the fixture metadata): the demo polygons are approximate placeholders near the DLG site; the
NDVI describes whatever land cover lies inside them, not necessarily a wheat crop in every year.

Run from ``prototype/``: ``.venv/Scripts/python.exe validation/science/ndvi_summary.py`` (offline).
Writes ``validation/results/science_ndvi_summary.json`` and ``science_ndvi_summary.png``.
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

from _common import COLORS, FIXTURES, RESULTS, fixture_info, header, plt_style, rel, setup_stdout, write_json
from agroduet.drought import indicators as ind

SCRIPT = "validation/science/ndvi_summary.py"
OUT_JSON = RESULTS / "science_ndvi_summary.json"
OUT_PNG = RESULTS / "science_ndvi_summary.png"
FIELDS = ("dlg-ww-01", "dlg-wb-01")
MIN_VALID_FRACTION = 0.5            # same rule as B1 (_ndvi_series) and the fixture (min_valid_fraction)
CUBE_S2_COVERAGE = ("2020-01-01", "2024-12-31")


def load(field_id: str) -> tuple[pd.DataFrame, dict]:
    df = pd.read_csv(FIXTURES / f"eo_ndvi_{field_id}.csv", parse_dates=["date"]).set_index("date").sort_index()
    meta = json.loads((FIXTURES / f"eo_ndvi_{field_id}.meta.json").read_text(encoding="utf-8"))
    return df, meta


def summarise(df: pd.DataFrame, meta: dict) -> dict:
    valid = df[(df["valid_fraction"] >= MIN_VALID_FRACTION) & df["ndvi_mean"].notna()]
    per_year = df.groupby(df.index.year).size()
    valid_year = valid.groupby(valid.index.year).size()
    gaps = valid.index.to_series().diff().dt.days.dropna()
    z = ind.ndvi_anomaly_z(df)          # B1: leave-one-year-out, >= 3 other years, >= 5 observations
    peaks = {}
    for y, g in valid.groupby(valid.index.year):
        i = g["ndvi_mean"].idxmax()
        jf = g[g.index.month.isin([1, 2])]["ndvi_mean"]
        ja = g[g.index.month.isin([7, 8])]["ndvi_mean"]
        spring = g[(g.index.day_of_year >= 91) & (g.index.day_of_year <= 135)]["ndvi_mean"]     # 1 Apr - 15 May
        # heuristic profile label (documented, not a crop classification): a winter cereal is green in
        # April / early May; a spring-sown row crop is still near bare soil then and peaks after 1 June
        if len(spring) and spring.mean() >= 0.6:
            label = "green in Apr-mid May (consistent with a winter crop)"
        elif len(spring) and spring.mean() < 0.35 and i.month >= 6:
            label = "bare in Apr-mid May, peak after 1 June (NOT consistent with a winter cereal)"
        else:
            label = "undetermined"
        peaks[int(y)] = {"peak_date": i.date().isoformat(), "peak_ndvi": float(g.loc[i, "ndvi_mean"]),
                         "peak_month": int(i.month), "n_valid": int(len(g)),
                         "apr_1_may_15_mean": float(spring.mean()) if len(spring) else None,
                         "apr_1_may_15_n": int(len(spring)),
                         "jan_feb_mean": float(jf.mean()) if len(jf) else None,
                         "jul_aug_mean": float(ja.mean()) if len(ja) else None,
                         "min_ndvi": float(g["ndvi_mean"].min()), "profile_label_heuristic": label}
    months_with_valid = sorted(set(int(m) for m in valid.index.month))
    return {
        "acquisitions": int(len(df)), "first": df.index.min().date().isoformat(), "last": df.index.max().date().isoformat(),
        "valid_scenes": int(len(valid)), "valid_share": float(len(valid) / len(df)),
        "valid_fraction_quantiles": {q: float(df["valid_fraction"].quantile(q)) for q in (0.1, 0.25, 0.5, 0.75)},
        "scenes_with_valid_fraction_0": int((df["valid_fraction"] == 0).sum()),
        "acquisitions_per_year": {int(k): int(v) for k, v in per_year.items()},
        "valid_scenes_per_year": {int(k): int(v) for k, v in valid_year.items()},
        "valid_scenes_per_month_all_years": {int(k): int(v) for k, v in valid.groupby(valid.index.month).size().items()},
        "months_without_any_valid_scene": [m for m in range(1, 13) if m not in months_with_valid],
        "gap_between_valid_scenes_days": {"median": float(gaps.median()), "max": float(gaps.max()),
                                          "max_gap_ends": valid.index[int(np.argmax(gaps.to_numpy())) + 1].date().isoformat()},
        "gaps_longer_than_16_days": int((gaps > ind.NDVI_MAX_AGE_DAYS).sum()),
        "ndvi_mean_range": [float(valid["ndvi_mean"].min()), float(valid["ndvi_mean"].max())],
        "seasonal_profile_per_year": peaks,
        "anomaly_z_computable": {"n": int(z.notna().sum()), "of_valid_dates": int(len(z)),
                                 "abs_z_gt_1": int((z.abs() > 1).sum()),
                                 "method": "agroduet.drought.indicators.ndvi_anomaly_z (leave-one-year-out, >= 3 other "
                                           "years and >= 5 observations within +-15 days, std floor 0.05)"},
        "run_counts_from_meta": {k: meta.get("run", {}).get(k) for k in ("n_items_found", "n_footprint_covering",
                                                                          "n_acquisitions", "n_cloud_ok", "n_read",
                                                                          "n_failed", "n_valid_scenes", "max_cloud")},
        "platforms": {str(k): int(v) for k, v in df["platform"].value_counts().items()},
        "tile_orbit": {str(k): int(v) for k, v in df.groupby(["mgrs_tile", "relative_orbit"]).size().items()},
    }


def plot(data: dict, path: Path) -> None:
    plt = plt_style()
    fig, axes = plt.subplots(2, 1, figsize=(13, 7.4), sharex=True)
    for ax, fid in zip(axes, FIELDS):
        df = data[fid]
        valid = df[(df["valid_fraction"] >= MIN_VALID_FRACTION) & df["ndvi_mean"].notna()]
        ax.fill_between(valid.index, valid["ndvi_p10"], valid["ndvi_p90"], color=COLORS["green"], alpha=0.15, lw=0,
                        label="p10-p90 of field pixels")
        ax.plot(valid.index, valid["ndvi_mean"], color=COLORS["green"], lw=2, marker="o", ms=3.5, label="field mean NDVI (valid scene)")
        inval = df[~df.index.isin(valid.index)]
        ax.scatter(inval.index, np.full(len(inval), 0.02), marker="|", s=60, color=COLORS["red"],
                   label="acquisition without valid pixels (< 50 % valid)")
        ax.set_ylim(0, 1)
        ax.set_ylabel("NDVI")
        ax.set_title(f"{fid}: {len(df)} acquisitions (cloud <= 40 %), {len(valid)} valid - Data Cube s2_l2a covers "
                     f"{CUBE_S2_COVERAGE[0][:7]} to {CUBE_S2_COVERAGE[1][:7]} only (no 2018 drought year)")
        ax.legend(loc="lower right", fontsize=7, ncol=3)
    fig.suptitle("S6 Sentinel-2 NDVI of the demo parcels (NOSTRADAMUS Germany Data Cube, B3 fixture)",
                 fontsize=11, fontweight="bold")
    fig.tight_layout(rect=(0, 0, 1, 0.95))
    fig.savefig(path, dpi=130)
    plt.close(fig)


def main() -> dict:
    setup_stdout()
    out, frames = {}, {}
    for fid in FIELDS:
        df, meta = load(fid)
        frames[fid] = df
        out[fid] = {"fixture": fixture_info(f"eo_ndvi_{fid}.csv"), "meta": fixture_info(f"eo_ndvi_{fid}.meta.json"),
                    "field_note": meta.get("field_note"), "source": meta.get("source", {}).get("name"),
                    "algo": meta.get("algo_version"), **summarise(df, meta)}
    plot(frames, OUT_PNG)
    result = {
        **header(SCRIPT, "S6 summary of the Sentinel-2 NDVI series of the demo fields (B3 fixtures)"),
        "coverage_facts": {
            "data_cube_s2_l2a_period": list(CUBE_S2_COVERAGE),
            "drought_year_2018_covered": False,
            "reason": "the NOSTRADAMUS Germany Data Cube s2_l2a collection starts in January 2020 and the B3 fixtures end "
                      "on 2024-12-31; 2018 and 2025 are outside the archive used",
            "anomaly_reference_years": "at most 5 (2020-2024); B1 flags limitation.ndvi_short_record (< 10 years)",
        },
        "fields": out,
        "figure": rel(OUT_PNG),
    }
    write_json(OUT_JSON, result)
    return result


if __name__ == "__main__":
    res = main()
    for fid in FIELDS:
        f = res["fields"][fid]
        print(fid, {k: f[k] for k in ("acquisitions", "valid_scenes", "first", "last", "valid_scenes_per_year",
                                      "months_without_any_valid_scene", "anomaly_z_computable")})
        print("  peaks:", {y: (p["peak_date"], round(p["peak_ndvi"], 2), None if p["jan_feb_mean"] is None else round(p["jan_feb_mean"], 2),
                               None if p["jul_aug_mean"] is None else round(p["jul_aug_mean"], 2))
                           for y, p in f["seasonal_profile_per_year"].items()})
        print("  gaps:", f["gap_between_valid_scenes_days"], "gaps>16d:", f["gaps_longer_than_16_days"])
    print("written:", rel(OUT_JSON))
