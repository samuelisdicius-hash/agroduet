# SPDX-License-Identifier: Apache-2.0
"""Standardized Precipitation Index (SPI) at daily resolution.

Method (McKee, Doesken & Kleist 1993, "The relationship of drought frequency and duration to time
scales", Proc. 8th Conf. on Applied Climatology, AMS, 179-184):

1. ``P_s(t)`` = precipitation summed over the ``scale_days`` days ending on day ``t`` (a window with a
   missing day is missing - no gap filling).
2. For every calendar month ``m`` of the *window end*, a two-parameter gamma distribution (location 0)
   is fitted by maximum likelihood to all non-zero ``P_s(t)`` of the calibration period (default
   1991-2020, the current WMO climate normal) whose window ends in month ``m``. The MLE is solved
   exactly (``ln a - digamma(a) = ln(mean) - mean(ln x)``); EDO's SPI uses the MLE estimators of Thom
   (1958) and Greenwood & Durand (1960) as cited by Cammalleri et al. (2021, NHESS 21:481-495).
3. Zero sums are handled with a mixed distribution. Following Stagge et al. (2015, "Candidate
   Distributions for Climatological Drought Indices (SPI and SPEI)", Int. J. Climatol. 35:4027-4040)
   as described by the climate_indices and xclim implementations and the Montana Climate Office
   GHCNd methods (the paywalled primary text was not re-read for this prototype): the probability of
   zero is the Weibull plotting position ``p0 = n0 / (n + 1)`` and a zero sum is scored at the centre of
   the zero probability mass ``(n0 + 1) / (2 (n + 1))`` instead of at ``p0`` (removes the positive
   bias of the classic McKee scoring). ``H(x) = p0 + (1 - p0) G(x)`` for ``x > 0``.
4. ``SPI = Phi^-1(H)``. The probability is clipped to ``[1e-9, 1 - 1e-9]`` only as a numerical guard
   (|SPI| <= ~6); no other bounding.

Notes / limitations:

* Daily SPI with monthly parameter sets can jump slightly at month boundaries (parameters change).
* Windows ending in a month are overlapping and autocorrelated; the effective sample size of each fit
  is far smaller than the number of daily values (~30 years x ~30 days).
* Sums below ``ZERO_THRESHOLD_MM`` (0.05 mm, half the 0.1 mm reporting resolution) count as zero.
* In arid months (e.g. Cyprus summer) too few non-zero sums exist; SPI is then NaN (undefined).
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from scipy import optimize, special, stats

__all__ = ["spi", "spi_parameters", "spi_from_parameters", "rolling_precip", "fit_gamma_mle", "ZERO_THRESHOLD_MM"]

ZERO_THRESHOLD_MM = 0.05
MIN_CALIB_YEARS = 10        # a month's fit needs data from >= 10 different years
MIN_NONZERO = 10            # ... and >= 10 non-zero sums
CDF_EPS = 1e-9              # numerical guard only


def _daily_series(precip_daily: pd.Series) -> pd.Series:
    """Validate and regularise a daily precipitation series (sorted, unique, gap-free calendar index)."""
    if not isinstance(precip_daily, pd.Series):
        raise TypeError("precip_daily must be a pandas Series")
    if not isinstance(precip_daily.index, pd.DatetimeIndex):
        raise TypeError("precip_daily must have a DatetimeIndex")
    s = pd.to_numeric(precip_daily, errors="coerce").astype("float64")
    s.index = s.index.normalize()
    s = s[~s.index.duplicated(keep="first")].sort_index()
    if s.empty:
        return s
    if (s < 0).any():
        raise ValueError("negative precipitation values")
    full = pd.date_range(s.index[0], s.index[-1], freq="D", name=s.index.name or "date")
    return s.reindex(full)


def rolling_precip(precip_daily: pd.Series, scale_days: int) -> pd.Series:
    """Sum of precipitation over the ``scale_days`` days ending on each day (NaN if any day missing)."""
    if int(scale_days) < 1:
        raise ValueError("scale_days must be >= 1")
    s = _daily_series(precip_daily)
    acc = s.rolling(int(scale_days), min_periods=int(scale_days)).sum()
    return acc.round(6)  # remove floating-point residue of the running sum


def fit_gamma_mle(x: np.ndarray | pd.Series) -> tuple[float, float]:
    """Maximum-likelihood gamma fit with location 0. Returns ``(shape alpha, scale beta)``.

    Solves ``ln(alpha) - digamma(alpha) = ln(mean(x)) - mean(ln(x))`` (strictly decreasing left side,
    unique root) with Brent's method; ``beta = mean(x) / alpha``. Values <= 0 are ignored.
    """
    arr = np.asarray(x, dtype="float64")
    arr = arr[np.isfinite(arr) & (arr > 0)]
    if arr.size < 2:
        raise ValueError("need at least two positive values")
    mean = float(arr.mean())
    a_stat = float(np.log(mean) - np.mean(np.log(arr)))
    if a_stat <= 1e-12:  # (near-)constant sample: degenerate, very peaked distribution
        alpha = 1e7
    else:
        def g(a: float) -> float:
            return float(np.log(a) - special.digamma(a) - a_stat)

        lo, hi = 1e-6, 1e7
        if g(hi) > 0:
            alpha = hi
        else:
            alpha = float(optimize.brentq(g, lo, hi, xtol=1e-12, rtol=1e-12, maxiter=500))
    return alpha, mean / alpha


def spi_parameters(precip_daily: pd.Series, scale_days: int, calib_start: str = "1991-01-01",
                   calib_end: str = "2020-12-31") -> pd.DataFrame:
    """Fitted mixed-gamma parameters per calendar month of the window end.

    Returns a DataFrame indexed by month (1..12) with columns ``alpha, beta, p0, p0_center, n, n_zero,
    n_years`` (NaN parameters where the month cannot be fitted).
    """
    acc = rolling_precip(precip_daily, scale_days)
    return _parameters_from_acc(acc, calib_start, calib_end)


def _parameters_from_acc(acc: pd.Series, calib_start: str, calib_end: str) -> pd.DataFrame:
    calib = acc.loc[(acc.index >= pd.Timestamp(calib_start)) & (acc.index <= pd.Timestamp(calib_end))].dropna()
    rows = []
    for month in range(1, 13):
        sample = calib[calib.index.month == month]
        n = int(sample.size)
        zero = sample.to_numpy() < ZERO_THRESHOLD_MM
        n_zero = int(zero.sum())
        n_years = int(sample.index.year.nunique()) if n else 0
        nonzero = sample.to_numpy()[~zero]
        alpha = beta = p0 = p0c = np.nan
        if n_years >= MIN_CALIB_YEARS and nonzero.size >= MIN_NONZERO:
            alpha, beta = fit_gamma_mle(nonzero)
            p0 = n_zero / (n + 1.0)
            p0c = (n_zero + 1.0) / (2.0 * (n + 1.0))
        rows.append({"month": month, "alpha": alpha, "beta": beta, "p0": p0, "p0_center": p0c,
                     "n": n, "n_zero": n_zero, "n_years": n_years})
    return pd.DataFrame(rows).set_index("month")


def spi_from_parameters(acc: pd.Series, params: pd.DataFrame) -> pd.Series:
    """Transform accumulated precipitation to SPI with the given monthly parameters."""
    values = acc.to_numpy(dtype="float64")
    months = acc.index.month.to_numpy()
    prob = np.full(values.shape, np.nan)
    for month, row in params.iterrows():
        if not np.isfinite(row["alpha"]):
            continue
        sel = (months == month) & np.isfinite(values)
        if not sel.any():
            continue
        x = values[sel]
        cdf = stats.gamma.cdf(x, a=row["alpha"], scale=row["beta"])
        h = row["p0"] + (1.0 - row["p0"]) * cdf
        h = np.where(x < ZERO_THRESHOLD_MM, row["p0_center"], h)
        prob[sel] = h
    out = stats.norm.ppf(np.clip(prob, CDF_EPS, 1.0 - CDF_EPS))
    return pd.Series(out, index=acc.index, name=acc.name)


def spi(precip_daily: pd.Series, scale_days: int, calib_start: str = "1991-01-01",
        calib_end: str = "2020-12-31") -> pd.Series:
    """Daily SPI for a ``scale_days`` accumulation window (e.g. 30 = SPI-1, 90 = SPI-3).

    Parameters are fitted per calendar month of the window end over ``[calib_start, calib_end]`` and
    applied to the whole record. Returns a float Series on a gap-free daily index spanning the input
    (NaN for the first ``scale_days - 1`` days, for windows with missing data and for months without
    a valid fit). The Series name is ``spi_<scale_days>d``.
    """
    acc = rolling_precip(precip_daily, scale_days)
    params = _parameters_from_acc(acc, calib_start, calib_end)
    out = spi_from_parameters(acc, params)
    out.name = f"spi_{int(scale_days)}d"
    out.attrs["calibration"] = f"{calib_start}/{calib_end}"
    out.attrs["months_fitted"] = int(np.isfinite(params["alpha"]).sum())
    return out
