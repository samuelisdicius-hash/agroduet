# SPDX-License-Identifier: Apache-2.0
"""Shared helpers of the scientific validation scripts (``validation/science/*.py``).

Nothing in here computes a validation result by itself: the helpers load data, call the AgroDuet
library exactly as the engine does, compute standard statistics and write the evidence files
(``validation/results/science_*``). Every number in an evidence file is produced by a script run;
nothing is typed in by hand.
"""
from __future__ import annotations

import hashlib
import json
import math
import platform
import sys
from datetime import date, datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Iterable, Sequence

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agroduet import config  # noqa: E402
from agroduet.drought import indicators as ind  # noqa: E402

RESULTS = ROOT / "validation" / "results"
FIXTURES = ROOT / "tests" / "fixtures"
SCIENCE_CACHE = Path(config.CACHE_DIR) / "science"


# ------------------------------------------------------------------------------------------------
# provenance / output
# ------------------------------------------------------------------------------------------------
def sha256(path: Path) -> str:
    """SHA-256 hex digest of a file."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def rel(path: Path | str) -> str:
    """Path relative to the prototype root (forward slashes) for evidence files."""
    p = Path(path).resolve()
    try:
        return p.relative_to(ROOT).as_posix()
    except ValueError:
        return p.as_posix()


def versions(*extra: str) -> dict[str, str]:
    """Versions of Python and the numerical packages used (reproducibility)."""
    out = {"python": platform.python_version()}
    for pkg in ("numpy", "scipy", "pandas", "matplotlib", *extra):
        try:
            out[pkg] = version(pkg)
        except PackageNotFoundError:
            out[pkg] = "not installed"
    return out


def fixture_info(name: str) -> dict[str, str]:
    """File name and SHA-256 of a committed test fixture."""
    path = FIXTURES / name
    return {"file": rel(path), "sha256": sha256(path)}


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating, float)):
        v = float(obj)
        return None if not math.isfinite(v) else v
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    if obj is pd.NaT:
        return None
    if isinstance(obj, pd.Timestamp):
        return obj.date().isoformat() if obj == obj.normalize() else obj.isoformat()
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    return obj


def write_json(path: Path, payload: dict) -> Path:
    """Write ``payload`` (NaN/inf -> null, numpy -> python) as indented UTF-8 JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_jsonable(payload), indent=1, ensure_ascii=False), encoding="utf-8")
    return path


def header(script: str, purpose: str) -> dict[str, Any]:
    """Common header of every evidence JSON."""
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "script": script,
        "purpose": purpose,
        "versions": versions(),
    }


def setup_stdout() -> None:
    """UTF-8 console output on Windows (station names contain umlauts)."""
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except (AttributeError, ValueError):
        pass


# ------------------------------------------------------------------------------------------------
# charts (static PNG evidence; validated default palette of the data-viz guidelines)
# ------------------------------------------------------------------------------------------------
COLORS = {
    "surface": "#fcfcfb", "ink": "#0b0b0b", "ink2": "#52514e", "muted": "#898781",
    "grid": "#e1e0d9", "axis": "#c3c2b7",
    "blue": "#2a78d6", "orange": "#eb6834", "aqua": "#1baf7a", "yellow": "#eda100",
    "magenta": "#e87ba4", "green": "#008300", "violet": "#6250d6", "red": "#e34948",
    # ordinal severity (status steps): watch < warning < alert
    "watch": "#fab219", "warning": "#ec835a", "alert": "#d03b3b",
}


def plt_style():
    """Matplotlib (Agg) with a quiet, consistent style; returns the pyplot module."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams.update({
        "figure.facecolor": COLORS["surface"], "axes.facecolor": COLORS["surface"],
        "savefig.facecolor": COLORS["surface"], "font.family": "sans-serif",
        "font.sans-serif": ["Segoe UI", "DejaVu Sans", "Arial"], "font.size": 9,
        "axes.edgecolor": COLORS["axis"], "axes.labelcolor": COLORS["ink2"],
        "axes.titlecolor": COLORS["ink"], "axes.titlesize": 10, "axes.titleweight": "bold",
        "xtick.color": COLORS["muted"], "ytick.color": COLORS["muted"],
        "axes.grid": True, "grid.color": COLORS["grid"], "grid.linewidth": 0.6,
        "axes.spines.top": False, "axes.spines.right": False,
        "legend.frameon": False, "legend.fontsize": 8, "lines.linewidth": 2.0,
    })
    return plt


# ------------------------------------------------------------------------------------------------
# statistics
# ------------------------------------------------------------------------------------------------
def pearson(a: Sequence[float], b: Sequence[float]) -> dict[str, float | int | None]:
    """Pearson r with two-sided p-value (scipy) on pairwise-complete data."""
    from scipy import stats

    x, y = _pairs(a, b)
    if len(x) < 3 or np.std(x) == 0 or np.std(y) == 0:
        return {"n": int(len(x)), "r": None, "p": None}
    r, p = stats.pearsonr(x, y)
    return {"n": int(len(x)), "r": float(r), "p": float(p)}


def spearman(a: Sequence[float], b: Sequence[float]) -> dict[str, float | int | None]:
    """Spearman rank correlation with two-sided p-value (scipy) on pairwise-complete data."""
    from scipy import stats

    x, y = _pairs(a, b)
    if len(x) < 3:
        return {"n": int(len(x)), "rho": None, "p": None}
    rho, p = stats.spearmanr(x, y)
    return {"n": int(len(x)), "rho": float(rho), "p": float(p)}


def _pairs(a: Sequence[float], b: Sequence[float]) -> tuple[np.ndarray, np.ndarray]:
    x = np.asarray(a, dtype=float)
    y = np.asarray(b, dtype=float)
    ok = np.isfinite(x) & np.isfinite(y)
    return x[ok], y[ok]


def error_stats(pred_minus_obs: Iterable[float]) -> dict[str, float | int | None]:
    """n, bias (mean error), MAE, RMSE, median absolute error and max |error|."""
    e = np.asarray([v for v in pred_minus_obs if v is not None and np.isfinite(v)], dtype=float)
    if e.size == 0:
        return {"n": 0, "bias": None, "mae": None, "rmse": None, "medae": None, "max_abs": None}
    return {"n": int(e.size), "bias": float(e.mean()), "mae": float(np.abs(e).mean()),
            "rmse": float(np.sqrt((e ** 2).mean())), "medae": float(np.median(np.abs(e))),
            "max_abs": float(np.abs(e).max())}


def contingency(pred: Sequence[bool], obs: Sequence[bool]) -> dict[str, Any]:
    """2x2 contingency table of yes/no events and the usual verification scores.

    hit rate (probability of detection, POD) = a / (a + c); false alarm rate (probability of false
    detection, POFD) = b / (b + d); false alarm ratio (FAR) = b / (a + b); Peirce skill score = POD -
    POFD; a = hits, b = false alarms, c = misses, d = correct negatives.
    """
    p = np.asarray(pred, dtype=bool)
    o = np.asarray(obs, dtype=bool)
    a = int((p & o).sum())
    b = int((p & ~o).sum())
    c = int((~p & o).sum())
    d = int((~p & ~o).sum())

    def ratio(num: int, den: int) -> float | None:
        return None if den == 0 else num / den

    pod = ratio(a, a + c)
    pofd = ratio(b, b + d)
    return {"hits": a, "false_alarms": b, "misses": c, "correct_negatives": d,
            "hit_rate_pod": pod, "false_alarm_rate_pofd": pofd, "false_alarm_ratio_far": ratio(b, a + b),
            "peirce_skill_score": None if pod is None or pofd is None else pod - pofd,
            "accuracy": ratio(a + d, a + b + c + d)}


def detrend_linear(years: Sequence[int], values: Sequence[float]) -> dict[str, Any]:
    """Least-squares linear trend; returns slope/intercept and relative anomalies (value / trend - 1)."""
    x = np.asarray(years, dtype=float)
    y = np.asarray(values, dtype=float)
    ok = np.isfinite(y)
    slope, intercept = np.polyfit(x[ok], y[ok], 1)
    trend = slope * x + intercept
    return {"slope_per_year": float(slope), "intercept": float(intercept), "trend": trend,
            "anomaly_abs": y - trend, "anomaly_rel": y / trend - 1.0}


# ------------------------------------------------------------------------------------------------
# AgroDuet drought classes for many days at once (exact replica of assess_drought's CDI chain)
# ------------------------------------------------------------------------------------------------
class LatestLookup:
    """O(1) equivalent of B1's ``_latest(series, t, MAX_DATA_LAG_DAYS)``: the latest finite value at a
    date in ``[t - lag, t]`` (None if there is none). Built once on a gap-free daily index."""

    def __init__(self, series: pd.Series, lag_days: int = ind.MAX_DATA_LAG_DAYS) -> None:
        s = pd.to_numeric(series, errors="coerce").astype(float)
        s.index = pd.DatetimeIndex(s.index).normalize()
        s = s[~s.index.duplicated(keep="first")].sort_index()
        # extend by the lag so that dates just after the record still see its last values (as _latest does)
        full = pd.date_range(s.index.min(), s.index.max() + pd.Timedelta(days=lag_days), freq="D")
        self.origin = full[0]
        self.values = s.reindex(full).ffill(limit=lag_days).to_numpy()

    def __call__(self, t: pd.Timestamp) -> float | None:
        i = (pd.Timestamp(t).normalize() - self.origin).days
        if i < 0 or i >= self.values.size:
            return None
        v = self.values[i]
        return None if not np.isfinite(v) else float(v)


def cdi_class_on(on: pd.Timestamp, spi1: LatestLookup, spi3: LatestLookup, sm_pct: LatestLookup,
                 ndvi_at=None) -> str:
    """CDI class on ``on`` with B1's 10-day persistence chain (36 spin-up steps).

    Mirrors the loop of :func:`agroduet.drought.indicators.assess_drought` (no NDVI unless ``ndvi_at``
    is given). The equivalence is checked against ``assess_drought`` itself in every script that uses
    it (``replica_check`` in the evidence JSON).
    """
    prev = "normal"
    for k in range(ind.CDI_SPINUP_STEPS, -1, -1):
        t = on - pd.Timedelta(days=ind.CDI_STEP_DAYS * k)
        nz = ndvi_at(t) if ndvi_at is not None else None
        prev = ind.classify_cdi(spi3(t), spi1(t), sm_pct(t), nz, prev)
    return prev


def daily_cdi_classes(daily: pd.DataFrame, days: pd.DatetimeIndex) -> pd.DataFrame:
    """Indicator values and CDI class for every day in ``days`` (B1 functions, no NDVI).

    ``daily`` must contain the 1991-2020 reference period (contract). Columns: ``spi_1, spi_3,
    soil_moisture_percentile, cdi_class``.
    """
    ser = ind.indicator_series(daily)
    spi1, spi3, pct = (LatestLookup(ser[c]) for c in ("spi_1", "spi_3", "soil_moisture_percentile"))
    rows = []
    for t in days:
        rows.append({"date": t, "spi_1": spi1(t), "spi_3": spi3(t), "soil_moisture_percentile": pct(t),
                     "cdi_class": cdi_class_on(t, spi1, spi3, pct)})
    return pd.DataFrame(rows).set_index("date").astype({"spi_1": float, "spi_3": float,
                                                        "soil_moisture_percentile": float})


def replica_check(field, daily: pd.DataFrame, table: pd.DataFrame, sample: Sequence[pd.Timestamp]) -> dict[str, Any]:
    """Compare the fast replica (``table``) with B1's ``assess_drought`` on sample days.

    ``assess_drought`` receives the history exactly as the engine hands it over
    (:func:`agroduet.engine.fusion.reference_frame`: data up to max(on, 2020-12-31)).
    """
    from agroduet.engine import fusion

    n_class = n_spi = 0
    max_diff = 0.0
    mismatches = []
    for t in sample:
        ref = fusion.reference_frame(daily, t.date())
        res = ind.assess_drought(field, t.date(), ref)
        st = res.status
        row = table.loc[t]
        same_class = st.cdi_class == row["cdi_class"]
        n_class += int(same_class)
        diffs = []
        # DroughtStatus rounds SPI to 2 and the percentile to 1 decimal; compare after the same rounding
        for a, b, nd in ((st.spi_1, row["spi_1"], 2), (st.spi_3, row["spi_3"], 2),
                         (st.soil_moisture_percentile, row["soil_moisture_percentile"], 1)):
            if a is None or b is None or not np.isfinite(b):
                continue
            diffs.append(abs(a - round(float(b), nd)))
        d = max(diffs) if diffs else 0.0
        max_diff = max(max_diff, d)
        n_spi += int(d <= 1e-9)
        if not same_class:
            mismatches.append({"date": str(t.date()), "assess_drought": st.cdi_class, "replica": row["cdi_class"]})
    return {"n_days_checked": len(sample), "class_identical": n_class,
            "indicators_within_rounding": n_spi, "max_abs_indicator_diff_after_rounding": max_diff,
            "mismatches": mismatches}
