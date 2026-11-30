# SPDX-License-Identifier: Apache-2.0
"""Reference check of AgroDuet's daily SPI against two independent open-source implementations.

Data: ``tests/fixtures/weather_daily_dlg.csv`` (ERA5 precipitation via Open-Meteo, DLG Bernburg-
Strenzfeld grid cell, 1991-2025). Calibration period 1991-2020 for all implementations.

* AgroDuet (``agroduet.drought.spi``): 90-day (and 30-day) rolling sums, gamma MLE per calendar month of
  the window end, Weibull / centre-of-mass zero handling.
* Reference A - ``standard_precip`` (same design: rolling sums, ``freq_col`` = month of window end,
  ``fit_type="mle"``, gamma with loc fixed at 0, zero probability n0/n). Checks the implementation.
* Reference B - ``climate_indices`` (different design: daily periodicity with one gamma fit per day of
  a 366-day calendar, Thom (1958) approximation to the MLE, SPI clipped to +-3.09). Checks robustness of
  the result to methodological choices. Non-leap years get a synthetic 29 Feb (mean of 28 Feb and 1 Mar)
  as required by climate_indices; it is dropped again before comparison.

Extensions (scientific validator, S1): a distribution check of AgroDuet's SPI over the calibration period
(share of days below -1 / -1.5 / -2 against the standard-normal expectation 15.87 / 6.68 / 2.28 %, mean and
SD per calendar month) and a figure (scatter plots against both references and the 2017-2019 series).
Daily SPI values overlap in time (autocorrelated), so no significance test is attached to these shares.
The SPI computed from an independent INPUT (DWD rain gauge Bernburg instead of ERA5) is compared in S2
(``drought_backtest.py``, ``input_check_era5_vs_gauge``).

Run from ``prototype/``:  ``.venv/Scripts/python.exe validation/science/spi_reference_check.py``
Writes ``validation/results/science_spi_reference.json`` and ``science_spi_reference.png``. Nothing is
hard-coded: every number in the JSON is computed by this script from the fixture file (whose SHA-256 is
recorded).
"""
from __future__ import annotations

import hashlib
import json
import platform
import sys
import warnings
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agroduet.drought.spi import spi as agroduet_spi  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "weather_daily_dlg.csv"
OUT = ROOT / "validation" / "results" / "science_spi_reference.json"
OUT_PNG = ROOT / "validation" / "results" / "science_spi_reference.png"
NORMAL_SHARES = {"below_-1.0": 0.158655, "below_-1.5": 0.066807, "below_-2.0": 0.022750}  # Phi(-1), Phi(-1.5), Phi(-2)
CALIB = (1991, 2020)
CLIP = 3.09  # climate_indices clips SPI to +-3.09


def ref_standard_precip(precip: pd.Series, scale: int) -> pd.Series:
    from standard_precip import SPI

    df = pd.DataFrame({"date": precip.index, "precip": precip.to_numpy()})
    df["month"] = df["date"].dt.month.astype(int)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        res = SPI().calculate(df, "date", ["precip"], freq_col="month", scale=scale, fit_type="mle",
                              dist_type="gam", baseline_start=CALIB[0], baseline_end=CALIB[1])
    col = [c for c in res.columns if c.endswith("_calculated_index")][0]
    return pd.Series(res[col].to_numpy(), index=pd.DatetimeIndex(res["date"]), name="standard_precip")


def ref_climate_indices(precip: pd.Series, scale: int) -> pd.Series:
    from climate_indices.drought import indices as ci
    from climate_indices import utils as ci_utils
    from climate_indices.vocabulary import Distribution, Periodicity

    years = precip.index.year
    y0, n_years = int(years.min()), int(years.max() - years.min() + 1)
    v366 = ci_utils.transform_to_366day(precip.to_numpy(dtype=float), y0, n_years)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        out366 = ci.spi(v366, scale, Distribution.gamma, y0, CALIB[0], CALIB[1], Periodicity.daily)
    greg = ci_utils.transform_to_gregorian(out366, y0)[: len(precip)]
    return pd.Series(greg, index=precip.index, name="climate_indices")


def metrics(a: pd.Series, b: pd.Series, mask: pd.Series | None = None) -> dict:
    df = pd.concat({"a": a, "b": b}, axis=1).dropna()
    if mask is not None:
        df = df.loc[mask.reindex(df.index).fillna(False).to_numpy()]
    diff = df["a"] - df["b"]
    dry_a, dry_b = df["a"] < -1.0, df["b"] < -1.0
    return {
        "n_days": int(len(df)),
        "pearson_r": float(np.corrcoef(df["a"], df["b"])[0, 1]),
        "mae": float(diff.abs().mean()),
        "rmse": float(np.sqrt((diff ** 2).mean())),
        "bias_agroduet_minus_ref": float(diff.mean()),
        "max_abs_diff": float(diff.abs().max()),
        "p99_abs_diff": float(diff.abs().quantile(0.99)),
        "agreement_spi_below_minus1": float((dry_a == dry_b).mean()),
        "days_below_minus1": {"agroduet": int(dry_a.sum()), "reference": int(dry_b.sum())},
    }


def distribution_check(ours: pd.Series, calib_mask: pd.Series) -> dict:
    """Share of calibration-period days below -1 / -1.5 / -2 vs. N(0,1), and mean/SD per calendar month."""
    from scipy import stats

    x = ours[calib_mask.reindex(ours.index).fillna(False).to_numpy()].dropna()
    shares = {k: float((x < float(k.split("_")[1])).mean()) for k in NORMAL_SHARES}
    by_month = x.groupby(x.index.month).agg(["mean", "std", "count"])
    return {
        "n_days": int(x.size),
        "share_below": shares,
        "standard_normal_share_below": NORMAL_SHARES,
        "per_calendar_month": {int(m): {"mean": float(r["mean"]), "sd": float(r["std"]), "n": int(r["count"])}
                               for m, r in by_month.iterrows()},
        "max_abs_monthly_mean": float(by_month["mean"].abs().max()),
        "monthly_sd_range": [float(by_month["std"].min()), float(by_month["std"].max())],
        "ks_statistic_vs_n01": float(stats.kstest(x.to_numpy(), "norm").statistic),
        "note": "daily SPI values are serially correlated (overlapping windows): shares are descriptive, no p-value",
    }


def plot(series: dict, path: Path) -> None:
    """Scatter plots (AgroDuet vs. both references) and the 2017-2019 SPI series."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    surface, ink2, muted, grid = "#fcfcfb", "#52514e", "#898781", "#e1e0d9"
    blue, orange = "#2a78d6", "#eb6834"
    plt.rcParams.update({"figure.facecolor": surface, "axes.facecolor": surface, "savefig.facecolor": surface,
                         "font.size": 9, "axes.grid": True, "grid.color": grid, "grid.linewidth": 0.6,
                         "axes.spines.top": False, "axes.spines.right": False, "axes.edgecolor": "#c3c2b7",
                         "xtick.color": muted, "ytick.color": muted, "axes.labelcolor": ink2,
                         "legend.frameon": False})
    fig, axes = plt.subplots(2, 3, figsize=(14, 8.4))
    for row, scale in enumerate((90, 30)):
        ours, ref_a, ref_b = series[scale]
        refs = ((ref_a, "standard_precip", "same design", blue), (ref_b, "climate_indices", "366-day fits, Thom MLE", orange))
        for col, (ref, name, design, color) in enumerate(refs):
            ax = axes[row, col]
            o = ours.clip(-CLIP, CLIP) if name == "climate_indices" else ours
            df = pd.concat({"a": o, "b": ref}, axis=1).dropna()
            ax.scatter(df["b"], df["a"], s=2, alpha=0.25, color=color, rasterized=True)
            ax.plot([-4, 4], [-4, 4], color=muted, lw=1, ls="--")
            ax.set_xlim(-4, 4)
            ax.set_ylim(-4, 4)
            d = (df["a"] - df["b"]).abs()
            r = float(np.corrcoef(df["a"], df["b"])[0, 1])
            ax.set_title(f"SPI-{scale // 30}: AgroDuet vs {name} ({design})\n"
                         f"r = {r:.5f}, MAE = {d.mean():.2g}, max|d| = {d.max():.2g}, n = {len(df)}", fontsize=9)
            ax.set_xlabel(f"{name} SPI-{scale // 30}")
            ax.set_ylabel("AgroDuet SPI" + (" (clipped to +-3.09)" if name == "climate_indices" else ""))
        ax = axes[row, 2]
        win = slice("2017-01-01", "2019-12-31")
        ax.plot(ours.loc[win].index, ours.loc[win], color=ink2, lw=2, label="AgroDuet")
        ax.plot(ref_a.loc[win].index, ref_a.loc[win], color=blue, lw=1, ls="--", label="standard_precip")
        ax.plot(ref_b.loc[win].index, ref_b.loc[win], color=orange, lw=1, label="climate_indices")
        ax.axhline(-1, color=muted, lw=0.8, ls=":")
        import matplotlib.dates as mdates

        ax.xaxis.set_major_locator(mdates.YearLocator())
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
        ax.set_title(f"SPI-{scale // 30}, 2017-2019 (DLG ERA5 grid cell)", fontsize=9)
        ax.legend(loc="lower left", fontsize=7)
    fig.suptitle("S1 SPI correctness: AgroDuet vs. two independent open-source implementations "
                 "(DLG Bernburg, ERA5, 1991-2025, calibration 1991-2020)", fontsize=10, fontweight="bold")
    fig.tight_layout(rect=(0, 0, 1, 0.96))
    fig.savefig(path, dpi=130)
    plt.close(fig)


def main() -> dict:
    daily = pd.read_csv(FIXTURE, index_col=0, parse_dates=True)
    precip = daily["precip"].astype(float)
    sha = hashlib.sha256(FIXTURE.read_bytes()).hexdigest()
    result: dict = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "script": "validation/science/spi_reference_check.py",
        "data": {"file": "tests/fixtures/weather_daily_dlg.csv", "sha256": sha,
                 "start": str(precip.index.min().date()), "end": str(precip.index.max().date()),
                 "source": "ERA5 (Open-Meteo era5_seamless), DLG Bernburg-Strenzfeld grid cell"},
        "calibration_period": f"{CALIB[0]}-{CALIB[1]}",
        "versions": {"python": platform.python_version(), "numpy": version("numpy"), "scipy": version("scipy"),
                     "pandas": version("pandas"), "standard_precip": version("standard_precip"),
                     "climate_indices": version("climate_indices")},
        "scales": {},
    }
    calib_mask = pd.Series((precip.index.year >= CALIB[0]) & (precip.index.year <= CALIB[1]), index=precip.index)
    plot_series: dict = {}
    for scale in (90, 30):
        ours = agroduet_spi(precip, scale, f"{CALIB[0]}-01-01", f"{CALIB[1]}-12-31")
        ref_a = ref_standard_precip(precip, scale)
        ref_b = ref_climate_indices(precip, scale)
        plot_series[scale] = (ours, ref_a, ref_b)
        ours_clipped = ours.clip(-CLIP, CLIP)
        result["scales"][f"spi_{scale}d"] = {
            "agroduet_calibration_mean": float(ours[calib_mask].mean()),
            "agroduet_calibration_sd": float(ours[calib_mask].std()),
            "vs_standard_precip": {"all_days": metrics(ours, ref_a), "calibration_period": metrics(ours, ref_a, calib_mask)},
            "vs_climate_indices": {"all_days": metrics(ours_clipped, ref_b),
                                   "calibration_period": metrics(ours_clipped, ref_b, calib_mask),
                                   "note": "AgroDuet values clipped to +-3.09 like climate_indices before comparison"},
            "example_2018_06_20": {"agroduet": float(ours.loc["2018-06-20"]),
                                   "standard_precip": float(ref_a.loc["2018-06-20"]),
                                   "climate_indices": float(ref_b.loc["2018-06-20"])},
            "distribution_check_calibration_period": distribution_check(ours, calib_mask),
        }
    plot(plot_series, OUT_PNG)
    result["figure"] = "validation/results/science_spi_reference.png"
    result["requested_summary_1991_2025"] = {
        name: {ref: {k: block[ref]["all_days"][k] for k in ("n_days", "pearson_r", "mae", "max_abs_diff")}
               for ref in ("vs_standard_precip", "vs_climate_indices")}
        for name, block in result["scales"].items()}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(result, indent=1), encoding="utf-8")
    return result


if __name__ == "__main__":
    res = main()
    for name, block in res["scales"].items():
        for ref in ("vs_standard_precip", "vs_climate_indices"):
            m = block[ref]["all_days"]
            print(f"{name} {ref:20s} n={m['n_days']:6d} r={m['pearson_r']:.5f} MAE={m['mae']:.3g} "
                  f"RMSE={m['rmse']:.4f} max|d|={m['max_abs_diff']:.3f} agree(<-1)={m['agreement_spi_below_minus1']:.4f}")
    print(f"written: {OUT.relative_to(ROOT)}")
