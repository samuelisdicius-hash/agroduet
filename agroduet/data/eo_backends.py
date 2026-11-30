# SPDX-License-Identifier: Apache-2.0
"""Field-level Sentinel-2 NDVI time series from the NOSTRADAMUS Data Cube (Tier B, Earth observation).

Two interchangeable implementations of :class:`EOBackend`:

* :class:`StacEOBackend` - scene discovery in the public NOSTRADAMUS Data Cube Explorer STAC
  (:class:`~agroduet.data.stac_eo.NostradamusStac`) and Cloud-Optimized-GeoTIFF range reads of ONLY the
  field window (rasterio windowed reads in the item's native UTM grid, hrefs signed with
  ``planetary_computer.sign``). Unit-tested offline with real fixtures and run live (2020-2024, DLG demo
  field, ``tests/fixtures/eo_ndvi_dlg-ww-01.csv``).
* :class:`DatacubeEOBackend` - the same API through ``datacube.Datacube().load(...)``, which is how
  applications access the Data Cube inside the NOSTRADAMUS Cube-in-a-Box container. It is written against
  the documented datacube API but has NOT been executed against a real index (datacube is not available
  outside CiaB): **to be tested in the Cube-in-a-Box JupyterHub during Sprint 1**. Its control flow is
  unit-tested with a fake datacube and its pixel logic is shared with the STAC backend.

Pixel processing (shared by both backends, :func:`scene_ndvi_stats`):

1. Scene Classification Layer (SCL, 20 m) is brought onto the 10 m grid by pixel replication (exact,
   because the 10 m and 20 m Sentinel-2 grids share their origin; a nearest-neighbour fallback handles
   misaligned grids). Only classes 4 (vegetation) and 5 (not vegetated / bare soil) are kept; 0 no data,
   1 saturated/defective, 2 cast shadows, 3 cloud shadows, 6 water, 7 unclassified, 8/9 cloud medium/high
   probability, 10 thin cirrus and 11 snow/ice are masked (class table: ESA SentiWiki "S2 Processing").
2. Digital numbers to surface reflectance: ``SR = (DN + BOA_ADD_OFFSET) / 10000`` with
   ``BOA_ADD_OFFSET = -1000`` for processing baseline >= 04.00 (25 Jan 2022) and 0 before; DN 0 is no
   data (ESA SentiWiki "S2 Products"). The baseline is read per item, because the Data Cube mixes
   baselines (2020: 02.12; 2021: 02.12/03.00/04.00; 2022-2024: 03.00-05.11 incl. reprocessed duplicates).
3. ``NDVI = (B08 - B04) / (B08 + B04)`` on pixels whose centre lies in the field polygon, that are clear
   (SCL 4/5), not no-data and have positive reflectance in both bands.
4. Per scene: mean, 10th/50th/90th percentile and standard deviation of NDVI; ``valid_fraction`` = valid
   pixels / field pixels. Scenes with ``valid_fraction < min_valid_fraction`` keep their row (so the
   masking stays auditable) but get NaN NDVI statistics. Scenes where the field is entirely no-data are
   dropped (the STAC spatial filter returns scenes whose real footprint misses the field).

The 0.5 default for ``min_valid_fraction`` is a heuristic, to be calibrated with DLG/ECoE observations in
Sprint 3. NDVI is computed from SCL-masked L2A reflectance only; residual undetected cloud/haze, BRDF and
sensor (S2A/S2B) differences are not corrected (lab prototype limitation).

Command line (reproduces the committed fixtures)::

    python -m agroduet.data.eo_backends ndvi --field dlg-ww-01 --start 2020-01-01 --end 2024-12-31 \
        --max-cloud 40 --out tests/fixtures/eo_ndvi_dlg-ww-01.csv --measure-bytes
    python -m agroduet.data.eo_backends fixture --field dlg-ww-01 --date 2024-05-15 --out-dir tests/fixtures
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import logging
import math
import os
import re
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence, runtime_checkable

import numpy as np
import pandas as pd
import rasterio
import shapely
import xarray as xr
from affine import Affine
from pyproj import CRS, Transformer
from rasterio.enums import Resampling
from rasterio.features import geometry_mask
from rasterio.windows import Window, from_bounds
from rasterio.windows import bounds as window_bounds
from shapely.geometry import mapping, shape
from shapely.geometry.base import BaseGeometry

from .. import __version__ as AGRODUET_VERSION
from .. import config
from .stac_eo import (
    NostradamusStac,
    StacError,
    StacOfflineError,
    _as_date,
    boa_add_offset,
    country_key,
    dedupe_acquisitions,
    eo_source_ref,
    filter_items_covering,
    item_datetime,
    item_summary,
    processing_baseline,
    stac_url_for,
)

log = logging.getLogger(__name__)

__all__ = [
    "ALGO_VERSION",
    "COLUMNS",
    "DatacubeEOBackend",
    "EOBackend",
    "EODataUnavailable",
    "FieldWindow",
    "NDVI_COLUMNS",
    "NostradamusStac",
    "SCL_CLASSES",
    "SCL_KEEP_DEFAULT",
    "StacEOBackend",
    "eo_source_ref",
    "export_cog",
    "field_mask",
    "item_summary",
    "load_ndvi_fixture",
    "ndvi_fixture_path",
    "parse_boa_add_offsets",
    "project_geometry",
    "read_field_window",
    "read_ndvi_csv",
    "save_field_clips",
    "scene_ndvi_stats",
    "utm_crs_for",
    "write_ndvi_csv",
]

#: Sentinel-2 L2A Scene Classification classes (ESA SentiWiki "S2 Processing", Table 3).
SCL_CLASSES: dict[int, str] = {
    0: "no_data",
    1: "saturated_or_defective",
    2: "cast_shadows",
    3: "cloud_shadows",
    4: "vegetation",
    5: "not_vegetated",
    6: "water",
    7: "unclassified",
    8: "cloud_medium_probability",
    9: "cloud_high_probability",
    10: "thin_cirrus",
    11: "snow_or_ice",
}
#: SCL classes treated as clear observations of the field surface.
SCL_KEEP_DEFAULT: tuple[int, ...] = (4, 5)
S2_NODATA = 0
S2_QUANTIFICATION = 10_000
#: Version tag of the pixel algorithm; part of the per-scene cache key.
ALGO_VERSION = "agroduet-ndvi-scl45-boa-v1"
#: Columns guaranteed by the EOBackend contract.
NDVI_COLUMNS: list[str] = ["ndvi_mean", "ndvi_p10", "ndvi_p90", "valid_fraction"]
#: All columns returned by the backends (contract columns first, then provenance/diagnostics).
COLUMNS: list[str] = NDVI_COLUMNS + [
    "ndvi_median", "ndvi_std", "n_valid", "n_pixels", "cloud_cover", "processing_baseline", "boa_offset",
    "mgrs_tile", "relative_orbit", "platform", "item_id", "scl_counts",
]
_NDVI_STAT_COLUMNS = ["ndvi_mean", "ndvi_p10", "ndvi_p90", "ndvi_median", "ndvi_std"]
_STR_COLUMNS = ["processing_baseline", "mgrs_tile", "platform", "item_id", "scl_counts"]

#: GDAL configuration for efficient, robust COG range reads over HTTPS.
GDAL_ENV: dict[str, str] = {
    "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
    "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".tif,.TIF,.tiff",
    "GDAL_HTTP_MULTIRANGE": "YES",
    "GDAL_HTTP_MERGE_CONSECUTIVE_RANGES": "YES",
    "GDAL_HTTP_MAX_RETRY": "4",
    "GDAL_HTTP_RETRY_DELAY": "1",
    "GDAL_HTTP_TIMEOUT": "60",
    "GDAL_HTTP_CONNECTTIMEOUT": "20",
    "VSI_CACHE": "TRUE",
}


class EODataUnavailable(RuntimeError):
    """EO data could not be obtained (no backend, network failure in strict mode, ...)."""


@runtime_checkable
class EOBackend(Protocol):
    """Anything that can produce a field NDVI time series (contract in docs/CONTRACT.md, B3)."""

    def ndvi_timeseries(self, geometry: dict, start: date, end: date, max_cloud: float = 60) -> pd.DataFrame:
        """NDVI statistics per acquisition date for a GeoJSON polygon (EPSG:4326).

        Returns a DataFrame indexed by ``date`` (tz-naive ``DatetimeIndex``) with at least the columns
        ``ndvi_mean, ndvi_p10, ndvi_p90, valid_fraction``.
        """
        ...


# --------------------------------------------------------------------------------------------------
# Geometry helpers
# --------------------------------------------------------------------------------------------------
def project_geometry(geometry: Mapping[str, Any] | BaseGeometry, dst_crs: Any) -> BaseGeometry:
    """Reproject a GeoJSON geometry (EPSG:4326, lon/lat) to ``dst_crs`` (EPSG code, WKT or CRS object)."""
    geom = geometry if isinstance(geometry, BaseGeometry) else shape(geometry)
    if hasattr(dst_crs, "to_wkt"):
        dst_crs = dst_crs.to_wkt()
    transformer = Transformer.from_crs("EPSG:4326", CRS.from_user_input(dst_crs), always_xy=True)
    return shapely.transform(geom, transformer.transform, interleaved=False)


def utm_crs_for(geometry: Mapping[str, Any]) -> str:
    """WGS 84 / UTM zone of the geometry centroid as ``"EPSG:326zz"`` (north) or ``"EPSG:327zz"``."""
    centroid = shape(geometry).centroid
    zone = min(max(int((centroid.x + 180.0) // 6.0) + 1, 1), 60)
    return f"EPSG:{(32600 if centroid.y >= 0 else 32700) + zone}"


def field_mask(geometry: BaseGeometry, out_shape: tuple[int, int], transform: Affine) -> np.ndarray:
    """Boolean mask of pixels whose centre lies inside ``geometry`` (already in the raster CRS).

    Falls back to ``all_touched`` when the polygon is smaller than a pixel and covers no pixel centre.
    """
    mask = geometry_mask([mapping(geometry)], out_shape=out_shape, transform=transform, all_touched=False,
                         invert=True)
    if not mask.any():
        mask = geometry_mask([mapping(geometry)], out_shape=out_shape, transform=transform, all_touched=True,
                             invert=True)
    return mask


def _geometry_key(geometry: Mapping[str, Any], scl_keep: Iterable[int]) -> str:
    """Stable short hash of (geometry, SCL classes, algorithm) for per-scene cache directories."""
    def rnd(obj: Any) -> Any:
        if isinstance(obj, float):
            return round(obj, 7)
        if isinstance(obj, (list, tuple)):
            return [rnd(v) for v in obj]
        if isinstance(obj, Mapping):
            return {k: rnd(v) for k, v in obj.items()}
        return obj

    payload = json.dumps({"g": rnd(dict(geometry)), "scl": sorted(int(c) for c in scl_keep), "algo": ALGO_VERSION},
                         sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


# --------------------------------------------------------------------------------------------------
# Pixel logic (shared, pure numpy)
# --------------------------------------------------------------------------------------------------
def scene_ndvi_stats(
    red_dn: np.ndarray,
    nir_dn: np.ndarray,
    scl: np.ndarray,
    in_field: np.ndarray,
    *,
    boa_offset: int = 0,
    scl_keep: Iterable[int] = SCL_KEEP_DEFAULT,
    nodata: int = S2_NODATA,
    quantification: int = S2_QUANTIFICATION,
) -> dict[str, Any]:
    """NDVI statistics of one scene over one field.

    Args:
        red_dn, nir_dn: B04 / B08 digital numbers on the same grid.
        scl: Scene Classification Layer on the same grid (already upsampled to 10 m).
        in_field: boolean mask of field pixels.
        boa_offset: BOA_ADD_OFFSET of the product (-1000 for processing baseline >= 04.00, else 0).
        scl_keep: SCL classes treated as clear (default 4 vegetation, 5 not vegetated).
        nodata: digital number marking no data (0 for Sentinel-2 L2A).
        quantification: BOA quantification value (10000).

    Returns:
        dict with ``n_pixels`` (field pixels), ``n_valid``, ``n_nodata``, ``n_masked_scl``,
        ``n_nonpositive``, ``valid_fraction``, ``ndvi_mean/p10/median/p90/std`` (NaN if no valid pixel)
        and ``scl_counts`` (SCL class histogram inside the field).
    """
    red_dn = np.asarray(red_dn)
    nir_dn = np.asarray(nir_dn)
    scl = np.asarray(scl)
    in_field = np.asarray(in_field, dtype=bool)
    if not (red_dn.shape == nir_dn.shape == scl.shape == in_field.shape):
        raise ValueError(f"shape mismatch: red {red_dn.shape}, nir {nir_dn.shape}, scl {scl.shape}, "
                         f"mask {in_field.shape}")
    keep = np.asarray(sorted(int(c) for c in scl_keep))
    is_nodata = (red_dn == nodata) | (nir_dn == nodata) | (scl == 0)
    clear = np.isin(scl, keep)
    red = (red_dn.astype("float64") + boa_offset) / float(quantification)
    nir = (nir_dn.astype("float64") + boa_offset) / float(quantification)
    positive = (red > 0) & (nir > 0)
    valid = in_field & ~is_nodata & clear & positive

    n_field = int(in_field.sum())
    n_valid = int(valid.sum())
    classes, counts = np.unique(scl[in_field], return_counts=True)
    stats: dict[str, Any] = {
        "n_pixels": n_field,
        "n_valid": n_valid,
        "n_nodata": int((in_field & is_nodata).sum()),
        "n_masked_scl": int((in_field & ~is_nodata & ~clear).sum()),
        "n_nonpositive": int((in_field & ~is_nodata & clear & ~positive).sum()),
        "valid_fraction": (n_valid / n_field) if n_field else 0.0,
        "scl_counts": {int(c): int(n) for c, n in zip(classes, counts)},
    }
    if n_valid:
        r, n = red[valid], nir[valid]
        ndvi = (n - r) / (n + r)
        stats.update(
            ndvi_mean=float(np.mean(ndvi)),
            ndvi_p10=float(np.percentile(ndvi, 10)),
            ndvi_median=float(np.median(ndvi)),
            ndvi_p90=float(np.percentile(ndvi, 90)),
            ndvi_std=float(np.std(ndvi)),
        )
    else:
        stats.update({k: float("nan") for k in _NDVI_STAT_COLUMNS})
    return stats


_BOA_RE = re.compile(r"<BOA_ADD_OFFSET\b[^>]*\bband_id=\"(\d+)\"[^>]*>\s*(-?\d+)\s*</BOA_ADD_OFFSET>")
#: band_id order used in Sentinel-2 product metadata.
S2_BAND_IDS = ("B01", "B02", "B03", "B04", "B05", "B06", "B07", "B08", "B8A", "B09", "B10", "B11", "B12")


def parse_boa_add_offsets(mtd_xml: str) -> dict[str, int]:
    """BOA_ADD_OFFSET per band from an ``MTD_MSIL2A.xml`` document (empty dict before PB 04.00)."""
    out: dict[str, int] = {}
    for band_id, value in _BOA_RE.findall(mtd_xml):
        idx = int(band_id)
        out[S2_BAND_IDS[idx] if idx < len(S2_BAND_IDS) else band_id] = int(value)
    return out


# --------------------------------------------------------------------------------------------------
# Raster windows
# --------------------------------------------------------------------------------------------------
@dataclass
class FieldWindow:
    """Pixels of one scene around one field, all on the 10 m grid of the red/NIR bands."""

    red: np.ndarray
    nir: np.ndarray
    scl: np.ndarray
    field_mask: np.ndarray
    transform: Affine
    crs: str
    alignment: str  # "exact" (pixel replication) or "resampled" (nearest-neighbour fallback)


def _snap_window(bounds: Sequence[float], transform: Affine, width: int, height: int) -> Window | None:
    """Smallest integer pixel window containing ``bounds``, clipped to the raster; None if outside."""
    win = from_bounds(*bounds, transform=transform)
    c0 = math.floor(win.col_off + 1e-9)
    r0 = math.floor(win.row_off + 1e-9)
    c1 = math.ceil(win.col_off + win.width - 1e-9)
    r1 = math.ceil(win.row_off + win.height - 1e-9)
    c0, r0, c1, r1 = max(c0, 0), max(r0, 0), min(c1, width), min(r1, height)
    if c1 <= c0 or r1 <= r0:
        return None
    return Window(c0, r0, c1 - c0, r1 - r0)


def _integral_window(win: Window, tol: float = 1e-6) -> Window | None:
    """``win`` with integer offsets/sizes if it is integral within ``tol`` pixels, else None."""
    vals = (win.col_off, win.row_off, win.width, win.height)
    rounded = [round(float(v)) for v in vals]
    if all(abs(float(v) - r) <= tol for v, r in zip(vals, rounded)):
        return Window(*rounded)
    return None


def _inside(win: Window, width: int, height: int) -> bool:
    return win.col_off >= 0 and win.row_off >= 0 and win.col_off + win.width <= width and \
        win.row_off + win.height <= height


def read_field_window(
    hrefs: Mapping[str, str],
    geometry: Mapping[str, Any],
    *,
    red: str = "B04",
    nir: str = "B08",
    scl: str = "SCL",
) -> FieldWindow | None:
    """Read only the pixels around ``geometry`` from the red, NIR and SCL rasters (COG range reads).

    The field bounds are snapped outward to the (coarser) SCL grid; the matching red/NIR window is then
    an exact integer multiple and the SCL is replicated onto the 10 m grid. If the grids are not aligned,
    the red/NIR window is snapped on its own grid and the SCL is resampled with nearest neighbour.

    Args:
        hrefs: band name -> readable path/URL (signed URL, local file, ``/vsicurl/`` ...).
        geometry: GeoJSON polygon in EPSG:4326.

    Returns:
        :class:`FieldWindow`, or None when the field lies outside the rasters.
    """
    with rasterio.open(hrefs[scl]) as s_src:
        crs = s_src.crs
        geom = project_geometry(geometry, crs.to_wkt())
        win_s = _snap_window(geom.bounds, s_src.transform, s_src.width, s_src.height)
        if win_s is None:
            return None
        bounds_s = window_bounds(win_s, s_src.transform)
        scl_arr = s_src.read(1, window=win_s)
        with rasterio.open(hrefs[red]) as r_src, rasterio.open(hrefs[nir]) as n_src:
            if r_src.crs != crs or n_src.crs != crs:
                raise ValueError("red, NIR and SCL rasters must share one CRS")
            if r_src.transform != n_src.transform or r_src.shape != n_src.shape:
                raise ValueError("red and NIR rasters must share one pixel grid")
            win_r = _integral_window(from_bounds(*bounds_s, transform=r_src.transform))
            exact = (
                win_r is not None
                and _inside(win_r, r_src.width, r_src.height)
                and win_r.height % win_s.height == 0
                and win_r.width % win_s.width == 0
            )
            if exact:
                fy, fx = int(win_r.height // win_s.height), int(win_r.width // win_s.width)
                red_arr = r_src.read(1, window=win_r)
                nir_arr = n_src.read(1, window=win_r)
                scl_up = np.repeat(np.repeat(scl_arr, fy, axis=0), fx, axis=1)
                transform = r_src.window_transform(win_r)
                alignment = "exact"
            else:
                win_r = _snap_window(geom.bounds, r_src.transform, r_src.width, r_src.height)
                if win_r is None:
                    return None
                red_arr = r_src.read(1, window=win_r)
                nir_arr = n_src.read(1, window=win_r)
                transform = r_src.window_transform(win_r)
                b = window_bounds(win_r, r_src.transform)
                scl_up = s_src.read(1, window=from_bounds(*b, transform=s_src.transform), out_shape=red_arr.shape,
                                    resampling=Resampling.nearest, boundless=True, fill_value=0)
                alignment = "resampled"
    mask = field_mask(geom, red_arr.shape, transform)
    return FieldWindow(red=red_arr, nir=nir_arr, scl=scl_up, field_mask=mask, transform=transform,
                       crs=crs.to_wkt(), alignment=alignment)


# --------------------------------------------------------------------------------------------------
# Scene records -> DataFrame (shared by both backends)
# --------------------------------------------------------------------------------------------------
def _scene_record(item: Mapping[str, Any], stats: Mapping[str, Any], *, alignment: str) -> dict[str, Any]:
    props = item.get("properties", {}) or {}
    acquired = item_datetime(item)
    baseline = processing_baseline(item)
    offset, basis = boa_add_offset(item)
    status = "no_coverage" if stats["n_pixels"] == 0 or stats["n_nodata"] == stats["n_pixels"] else "ok"
    return {
        "status": status,
        "item_id": str(item.get("id")),
        "datetime": acquired.isoformat() if acquired else None,
        "cloud_cover": props.get("eo:cloud_cover"),
        "processing_baseline": f"{baseline[0]:02d}.{baseline[1]:02d}" if baseline else None,
        "boa_offset": offset,
        "boa_offset_basis": basis,
        "mgrs_tile": props.get("s2:mgrs_tile"),
        "relative_orbit": props.get("sat:relative_orbit"),
        "platform": props.get("platform"),
        "alignment": alignment,
        "algo": ALGO_VERSION,
        **dict(stats),
    }


def _fmt_scl_counts(counts: Any) -> str:
    if not isinstance(counts, Mapping):
        return "" if counts is None or (isinstance(counts, float) and math.isnan(counts)) else str(counts)
    return ";".join(f"{int(k)}:{int(v)}" for k, v in sorted(counts.items(), key=lambda kv: int(kv[0])))


def _empty_frame() -> pd.DataFrame:
    df = pd.DataFrame({c: pd.Series(dtype="float64") for c in COLUMNS}, index=pd.DatetimeIndex([], name="date"))
    for c in _STR_COLUMNS:
        df[c] = df[c].astype("object")
    return df


def _assemble(records: Iterable[Mapping[str, Any]], min_valid_fraction: float) -> pd.DataFrame:
    """Scene records -> one row per acquisition date (best scene per date), contract columns first."""
    rows = [dict(r) for r in records if r.get("status") == "ok"]
    if not rows:
        return _empty_frame()
    df = pd.DataFrame(rows)
    stamps = pd.to_datetime(df["datetime"], utc=True)
    df["date"] = stamps.dt.tz_localize(None).dt.normalize()
    df["cloud_cover"] = pd.to_numeric(df["cloud_cover"], errors="coerce")
    df = df.sort_values(["date", "n_valid", "cloud_cover"], ascending=[True, False, True], na_position="last")
    df = df.drop_duplicates("date", keep="first")
    low = df["valid_fraction"] < float(min_valid_fraction)
    df.loc[low, _NDVI_STAT_COLUMNS] = np.nan
    df["scl_counts"] = df["scl_counts"].map(_fmt_scl_counts)
    out = df.set_index("date")[COLUMNS].copy()
    out.index = pd.DatetimeIndex(out.index, name="date")
    for c in ("n_valid", "n_pixels", "boa_offset"):
        out[c] = out[c].astype("int64")
    return out


def _cloud_ok(item: Mapping[str, Any], max_cloud: float | None) -> bool:
    if max_cloud is None:
        return True
    cc = (item.get("properties", {}) or {}).get("eo:cloud_cover")
    return cc is None or float(cc) <= float(max_cloud)


def _year_chunks(d0: date, d1: date) -> list[tuple[date, date]]:
    """Split [d0, d1] at calendar-year boundaries (one cached STAC search per year)."""
    out: list[tuple[date, date]] = []
    cur = d0
    while cur <= d1:
        stop = min(date(cur.year, 12, 31), d1)
        out.append((cur, stop))
        cur = stop + timedelta(days=1)
    return out


_SAS_RE = re.compile(r"(https?://[^\s?\"']+)\?[^\s\"']*")


def _redact(text: str) -> str:
    """Remove URL query strings (SAS tokens) from error messages before they are logged or stored."""
    return _SAS_RE.sub(r"\1?<redacted>", text)


def _pc_sign(href: str) -> str:
    """Default href resolver: Planetary Computer SAS signing (tokens are cached by the library)."""
    import planetary_computer

    return planetary_computer.sign(href)


class _GdalNetworkMeter:
    """Diagnostics: sums the HTTP byte ranges that GDAL's ``/vsicurl/`` driver requests.

    GDAL debug output (``CPL_DEBUG=ON``, set by :class:`StacEOBackend` when ``measure_bytes=True``) is
    forwarded by rasterio to the ``rasterio`` logger; the ``VSICURL: Downloading <a>-<b>`` messages are
    parsed and summed (range lengths, i.e. bytes requested). Process-global; meant for one CLI run.
    """

    _RANGE = re.compile(r"(\d+)-(\d+)")

    def __init__(self) -> None:
        self.bytes = 0
        self.requests = 0
        self._lock = threading.Lock()
        self._logger = logging.getLogger("rasterio")
        self._saved: tuple[int, bool] | None = None
        self._handler: logging.Handler | None = None
        self._forward_level = logging.WARNING

    def _on_record(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
        except Exception:  # pragma: no cover - malformed record
            return
        if "Downloading" in msg and "VSICURL" in msg.upper():
            ranges = self._RANGE.findall(msg.split("Downloading", 1)[1].split("(", 1)[0])
            if ranges:
                with self._lock:
                    self.requests += 1
                    self.bytes += sum(int(b) - int(a) + 1 for a, b in ranges)
        if record.levelno >= self._forward_level:
            logging.getLogger().callHandlers(record)

    def __enter__(self) -> "_GdalNetworkMeter":
        meter = self

        class _Handler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                meter._on_record(record)

        self._forward_level = self._logger.getEffectiveLevel()
        self._saved = (self._logger.level, self._logger.propagate)
        self._handler = _Handler(level=logging.DEBUG)
        self._logger.addHandler(self._handler)
        self._logger.setLevel(logging.DEBUG)
        self._logger.propagate = False
        return self

    def __exit__(self, *exc: object) -> None:
        if self._handler is not None:
            self._logger.removeHandler(self._handler)
        if self._saved is not None:
            self._logger.setLevel(self._saved[0])
            self._logger.propagate = self._saved[1]


# --------------------------------------------------------------------------------------------------
# STAC backend
# --------------------------------------------------------------------------------------------------
class StacEOBackend:
    """NDVI time series from NOSTRADAMUS Data Cube STAC discovery + signed COG range reads.

    Pipeline per call: one cached STAC search per calendar year -> keep items whose footprint covers the
    field -> one item per acquisition (newest processing baseline) -> scene cloud filter
    (``eo:cloud_cover <= max_cloud``; items without the property are kept) -> per scene, read only the
    field window of B04, B08 (10 m) and SCL (20 m) -> :func:`scene_ndvi_stats`. Per-scene results are
    cached as JSON under ``cache_dir/ndvi/<geometry hash>/<item id>.json``, so repeated calls and offline
    mode (``AGRODUET_OFFLINE=1``) need no network for scenes processed before.

    Args:
        stac: STAC client; default :class:`NostradamusStac` for ``country``.
        country: Data Cube country (``"germany"``, ``"DE"``, ``"cyprus"`` ...), used for the default
            client and the provenance record.
        collection: STAC collection / Data Cube product (``"s2_l2a"``).
        sign: href resolver; default ``planetary_computer.sign``. Tests map hrefs to local files.
        cache_dir: per-scene cache root; default ``config.CACHE_DIR / "eo"``.
        scl_keep: SCL classes treated as clear.
        min_valid_fraction: NDVI statistics are NaN below this fraction of clear field pixels (heuristic).
        max_workers: parallel scene reads (each worker opens its own datasets).
        page_limit: STAC page size.
        offline: force offline/online; default follows ``AGRODUET_OFFLINE``.
        measure_bytes: count bytes requested from blob storage (GDAL debug parsing; diagnostics only).
        strict: raise :class:`EODataUnavailable` on STAC errors instead of returning partial results.
        bands: asset keys of the red, NIR and scene-classification bands.
        retry_delay_s: pause before the single per-scene retry after an I/O error (GDAL itself also
            retries HTTP 429/5xx, see :data:`GDAL_ENV`).
    """

    def __init__(
        self,
        stac: NostradamusStac | Any | None = None,
        *,
        country: str = "germany",
        collection: str = "s2_l2a",
        sign: Callable[[str], str] | None = None,
        cache_dir: str | os.PathLike[str] | None = None,
        scl_keep: Iterable[int] = SCL_KEEP_DEFAULT,
        min_valid_fraction: float = 0.5,
        max_workers: int = 4,
        page_limit: int = 100,
        offline: bool | None = None,
        measure_bytes: bool = False,
        strict: bool = False,
        bands: tuple[str, str, str] = ("B04", "B08", "SCL"),
        retry_delay_s: float = 2.0,
    ) -> None:
        self.country = country_key(country)
        self.retry_delay_s = max(0.0, float(retry_delay_s))
        self.stac = stac if stac is not None else NostradamusStac(stac_url_for(self.country))
        self.collection = collection
        self._sign = sign or _pc_sign
        self.cache_dir = Path(cache_dir) if cache_dir is not None else Path(config.CACHE_DIR) / "eo"
        self.scl_keep = tuple(sorted(int(c) for c in scl_keep))
        self.min_valid_fraction = float(min_valid_fraction)
        self.max_workers = max(1, int(max_workers))
        self.page_limit = int(page_limit)
        self._offline = offline
        self.measure_bytes = bool(measure_bytes)
        self.strict = bool(strict)
        self.red, self.nir, self.scl = bands
        #: Diagnostics of the last :meth:`ndvi_timeseries` call (also in ``df.attrs["eo_run"]``).
        self.last_run: dict[str, Any] = {}

    @property
    def offline(self) -> bool:
        """True when no network access is allowed (constructor flag or ``AGRODUET_OFFLINE=1``)."""
        if self._offline is not None:
            return self._offline
        return bool(config.OFFLINE) or os.getenv("AGRODUET_OFFLINE", "0") == "1"

    # -- public API ---------------------------------------------------------------------------------
    def discover(self, geometry: Mapping[str, Any], start: date | str, end: date | str,
                 max_cloud: float | None = 60, run: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Scenes that will be read for ``geometry``: footprint-filtered, de-duplicated, cloud-filtered."""
        run = run if run is not None else {}
        d0, d1 = _as_date(start), _as_date(end)
        items: list[dict[str, Any]] = []
        for c0, c1 in _year_chunks(d0, d1):
            try:
                items.extend(self.stac.search(self.collection, geometry, c0, c1, limit=self.page_limit))
            except StacOfflineError:
                run.setdefault("missing_chunks", []).append(f"{c0}/{c1}")
                log.warning("offline: no cached STAC search for %s/%s", c0, c1)
            except StacError as exc:
                run.setdefault("errors", []).append(_redact(f"search {c0}/{c1}: {exc}"))
                if self.strict:
                    raise EODataUnavailable(f"STAC search failed for {c0}/{c1}: {exc}") from exc
                log.warning("STAC search failed for %s/%s: %s", c0, c1, exc)
        run["n_items_found"] = len(items)
        items = filter_items_covering(items, geometry)
        run["n_footprint_covering"] = len(items)
        items = dedupe_acquisitions(items)
        run["n_acquisitions"] = len(items)
        items = [it for it in items if _cloud_ok(it, max_cloud)]
        run["n_cloud_ok"] = len(items)
        items.sort(key=lambda it: (it.get("properties", {}) or {}).get("datetime") or "")
        return items

    def ndvi_timeseries(self, geometry: dict, start: date, end: date, max_cloud: float = 60) -> pd.DataFrame:
        """Field NDVI statistics per acquisition date (see class docstring).

        Returns:
            DataFrame indexed by ``date`` (tz-naive, UTC calendar day of acquisition) with
            :data:`COLUMNS`; ``df.attrs["eo_run"]`` holds counts/diagnostics and ``df.attrs["source"]``
            the :class:`~agroduet.models.DataSourceRef`.
        """
        t0 = time.perf_counter()
        run: dict[str, Any] = {
            "collection": self.collection, "start": str(_as_date(start)), "end": str(_as_date(end)),
            "max_cloud": max_cloud, "min_valid_fraction": self.min_valid_fraction, "scl_keep": list(self.scl_keep),
            "algo": ALGO_VERSION, "offline": self.offline,
        }
        stac_stats0 = dict(getattr(self.stac, "stats", {}) or {})
        items = self.discover(geometry, start, end, max_cloud, run)
        records = self._process_items(items, geometry, run)
        df = _assemble(records, self.min_valid_fraction)
        stac_stats1 = dict(getattr(self.stac, "stats", {}) or {})
        run["stac_requests"] = stac_stats1.get("requests", 0) - stac_stats0.get("requests", 0)
        run["stac_bytes"] = stac_stats1.get("bytes", 0) - stac_stats0.get("bytes", 0)
        run["stac_cache_hits"] = stac_stats1.get("cache_hits", 0) - stac_stats0.get("cache_hits", 0)
        run["n_rows"] = int(len(df))
        run["n_valid_scenes"] = int(df["ndvi_mean"].notna().sum()) if len(df) else 0
        run["runtime_s"] = round(time.perf_counter() - t0, 2)
        newest = df.index.max() if len(df) else None
        freshness = None
        if newest is not None and not pd.isna(newest):
            freshness = round((datetime.now(timezone.utc).replace(tzinfo=None) - newest.to_pydatetime())
                              .total_seconds() / 3600.0, 1)
        # retrieved_at = when the pixels were last read from the archive (cached scenes keep their time)
        read_times = [r["computed_at"] for r in records if r.get("status") == "ok" and r.get("computed_at")]
        retrieved = datetime.fromisoformat(max(read_times)) if read_times else None
        df.attrs["eo_run"] = run
        df.attrs["source"] = eo_source_ref(self.country, collection=self.collection, retrieved_at=retrieved,
                                           freshness_hours=freshness).model_dump(mode="json")
        self.last_run = run
        return df

    # -- internals ----------------------------------------------------------------------------------
    def _gdal_env(self) -> dict[str, str]:
        env = dict(GDAL_ENV)
        if self.measure_bytes:
            env["CPL_DEBUG"] = "ON"
        return env

    def _cache_file(self, cache_dir: Path, item_id: str) -> Path:
        return cache_dir / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', item_id)}.json"

    def _read_cached(self, path: Path) -> dict[str, Any] | None:
        try:
            with path.open("r", encoding="utf-8") as fh:
                rec = json.load(fh)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            log.warning("ignoring unreadable EO cache entry %s (%s)", path, exc)
            return None
        if rec.get("algo") != ALGO_VERSION:
            return None
        if isinstance(rec.get("scl_counts"), Mapping):
            rec["scl_counts"] = {int(k): int(v) for k, v in rec["scl_counts"].items()}
        return rec

    def _write_cached(self, path: Path, rec: Mapping[str, Any]) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(rec, fh, allow_nan=True)
            os.replace(tmp, path)
        except OSError as exc:
            log.warning("could not write EO cache %s (%s)", path, exc)

    def _process_item(self, item: Mapping[str, Any], geometry: Mapping[str, Any]) -> dict[str, Any]:
        """Read one scene and compute its statistics (one retry for transient I/O errors)."""
        assets = item.get("assets", {}) or {}
        missing = [b for b in (self.red, self.nir, self.scl) if b not in assets or not assets[b].get("href")]
        if missing:
            return {"status": "missing_assets", "item_id": str(item.get("id")), "missing": missing,
                    "algo": ALGO_VERSION}
        last: Exception | None = None
        for attempt in range(2):
            try:
                hrefs = {b: self._sign(assets[b]["href"]) for b in (self.red, self.nir, self.scl)}
                with rasterio.Env(**self._gdal_env()):
                    fw = read_field_window(hrefs, geometry, red=self.red, nir=self.nir, scl=self.scl)
                if fw is None:
                    return {"status": "no_overlap", "item_id": str(item.get("id")), "algo": ALGO_VERSION}
                offset, _ = boa_add_offset(item)
                stats = scene_ndvi_stats(fw.red, fw.nir, fw.scl, fw.field_mask, boa_offset=offset,
                                         scl_keep=self.scl_keep)
                rec = _scene_record(item, stats, alignment=fw.alignment)
                rec["computed_at"] = datetime.now(timezone.utc).isoformat()
                return rec
            except (rasterio.errors.RasterioIOError, OSError) as exc:
                last = exc
                if attempt == 0:
                    time.sleep(self.retry_delay_s)
        raise EODataUnavailable(_redact(f"{type(last).__name__}: {last}"))

    def _process_items(self, items: Sequence[Mapping[str, Any]], geometry: Mapping[str, Any],
                       run: dict[str, Any]) -> list[dict[str, Any]]:
        cache_dir = self.cache_dir / "ndvi" / _geometry_key(geometry, self.scl_keep)
        records: list[dict[str, Any]] = []
        todo: list[Mapping[str, Any]] = []
        for it in items:
            rec = self._read_cached(self._cache_file(cache_dir, str(it.get("id"))))
            if rec is not None:
                records.append(rec)
            else:
                todo.append(it)
        run["n_from_cache"] = len(records)
        run["n_not_cached_offline"] = 0
        if todo and self.offline:
            run["n_not_cached_offline"] = len(todo)
            log.warning("offline: %d scenes are not in the EO cache and are skipped", len(todo))
            todo = []
        failures: list[dict[str, str]] = []
        meter: Any = _GdalNetworkMeter() if (self.measure_bytes and todo) else contextlib.nullcontext()
        t0 = time.perf_counter()
        with meter:
            if todo:
                try:  # warm the SAS token cache once before the workers start
                    self._sign(todo[0]["assets"][self.red]["href"])
                except Exception:  # noqa: BLE001 - the per-item call reports real failures
                    pass
            with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
                futures = {pool.submit(self._process_item, it, geometry): it for it in todo}
                for i, fut in enumerate(as_completed(futures), 1):
                    it = futures[fut]
                    try:
                        rec = fut.result()
                    except Exception as exc:  # noqa: BLE001 - isolate per-scene failures
                        error = _redact(f"{type(exc).__name__}: {exc}")[:300]
                        failures.append({"item_id": str(it.get("id")), "error": error})
                        continue
                    records.append(rec)
                    if rec.get("status") in ("ok", "no_coverage", "no_overlap", "missing_assets"):
                        self._write_cached(self._cache_file(cache_dir, rec["item_id"]), rec)
                    if i % 25 == 0 or i == len(futures):
                        log.info("EO scenes processed: %d/%d (%.0f s)", i, len(futures), time.perf_counter() - t0)
        run["n_read"] = len(todo) - len(failures)
        run["n_failed"] = len(failures)
        run["failures"] = failures
        run["read_seconds"] = round(time.perf_counter() - t0, 2)
        statuses: dict[str, int] = {}
        for rec in records:
            statuses[rec.get("status", "?")] = statuses.get(rec.get("status", "?"), 0) + 1
        run["status_counts"] = statuses
        if isinstance(meter, _GdalNetworkMeter):
            run["cog_bytes_requested"] = meter.bytes
            run["cog_range_requests"] = meter.requests
        return records


# --------------------------------------------------------------------------------------------------
# Open Data Cube backend (Cube-in-a-Box)
# --------------------------------------------------------------------------------------------------
def _xy_dims(arr: xr.DataArray) -> tuple[str, str]:
    for ydim, xdim in (("y", "x"), ("latitude", "longitude"), ("lat", "lon")):
        if ydim in arr.dims and xdim in arr.dims:
            return ydim, xdim
    if arr.ndim < 2:
        raise ValueError("array needs at least two spatial dimensions")
    return str(arr.dims[-2]), str(arr.dims[-1])


def _transform_from_coords(arr: xr.DataArray) -> Affine:
    """Affine transform of a regular grid from its 1-D pixel-centre coordinates."""
    ydim, xdim = _xy_dims(arr)
    xs = np.asarray(arr[xdim].values, dtype="float64")
    ys = np.asarray(arr[ydim].values, dtype="float64")
    res = arr.attrs.get("res") or arr.attrs.get("resolution")
    if xs.size >= 2:
        dx = float(xs[1] - xs[0])
        if not np.allclose(np.diff(xs), dx, rtol=0, atol=abs(dx) * 1e-6):
            raise ValueError("x coordinates are not regularly spaced")
    elif res:
        dx = float(np.atleast_1d(res)[0])
    else:
        raise ValueError("cannot infer x resolution from a single column; set attrs['res']")
    if ys.size >= 2:
        dy = float(ys[1] - ys[0])
        if not np.allclose(np.diff(ys), dy, rtol=0, atol=abs(dy) * 1e-6):
            raise ValueError("y coordinates are not regularly spaced")
    elif res:
        dy = -abs(float(np.atleast_1d(res)[-1]))
    else:
        raise ValueError("cannot infer y resolution from a single row; set attrs['res']")
    return Affine(dx, 0.0, float(xs[0]) - dx / 2.0, 0.0, dy, float(ys[0]) - dy / 2.0)


def _affine_from_xarray(arr: xr.DataArray | xr.Dataset) -> Affine:
    """Transform from odc-geo (``.odc.geobox``), datacube 1.8 (``.geobox``), attrs or coordinates."""
    try:
        geobox = arr.odc.geobox  # odc-geo accessor (datacube >= 1.9, odc-stac)
        if geobox is not None:
            return Affine(*tuple(geobox.affine)[:6])
    except Exception:  # noqa: BLE001 - accessor missing or no CRS information
        pass
    geobox = getattr(arr, "geobox", None)  # datacube 1.8 accessor
    if geobox is not None and getattr(geobox, "transform", None) is not None:
        return Affine(*tuple(geobox.transform)[:6])
    tr = arr.attrs.get("transform")
    if tr is not None:
        return tr if isinstance(tr, Affine) else Affine(*list(tr)[:6])
    data = arr if isinstance(arr, xr.DataArray) else arr[list(arr.data_vars)[0]]
    return _transform_from_coords(data)


def _crs_from_xarray(arr: xr.DataArray) -> Any | None:
    try:
        crs = arr.odc.crs
        if crs is not None:
            return crs.to_wkt()
    except Exception:  # noqa: BLE001
        pass
    for key in ("crs", "crs_wkt", "spatial_ref"):
        if arr.attrs.get(key):
            return arr.attrs[key]
    if "spatial_ref" in arr.coords:
        attrs = arr.coords["spatial_ref"].attrs
        for key in ("crs_wkt", "spatial_ref"):
            if attrs.get(key):
                return attrs[key]
    return None


class DatacubeEOBackend:
    """Same API as :class:`StacEOBackend`, through Open Data Cube inside the NOSTRADAMUS Cube-in-a-Box.

    STATUS: written against the documented datacube API (``Datacube.find_datasets``, ``Datacube.load``
    with ``x/y/crs``, ``output_crs``, ``resolution``, ``resampling`` and, where supported, ``patch_url``);
    NOT executed against a real index yet - to be tested in the Cube-in-a-Box JupyterHub during Sprint 1.
    The control flow is unit-tested with a fake datacube; pixel logic is shared with the STAC backend.

    Each selected dataset is loaded separately in the field's UTM zone at 10 m (pixel edges on multiples
    of 10 m, i.e. the native Sentinel-2 grid), so the BOA offset can be applied per processing baseline.

    Args:
        dc: an existing ``datacube.Datacube``; default ``datacube.Datacube(app=app)``.
        product: Data Cube product name (``"s2_l2a"``).
        bands: measurement names for red, NIR and SCL.
        patch_url: URL signer for assets in Planetary Computer blob storage; ``"auto"`` uses
            ``planetary_computer.sign`` when installed, ``None`` disables it.
    """

    def __init__(
        self,
        dc: Any | None = None,
        *,
        product: str = "s2_l2a",
        app: str = "agroduet",
        country: str = "germany",
        bands: tuple[str, str, str] = ("B04", "B08", "SCL"),
        scl_keep: Iterable[int] = SCL_KEEP_DEFAULT,
        min_valid_fraction: float = 0.5,
        resolution_m: float = 10.0,
        patch_url: Callable[[str], str] | str | None = "auto",
    ) -> None:
        if dc is None:
            try:
                import datacube  # type: ignore[import-not-found]
            except ImportError as exc:
                raise EODataUnavailable(
                    "the 'datacube' package is not installed; DatacubeEOBackend is meant to run inside the "
                    "NOSTRADAMUS Cube-in-a-Box container (use StacEOBackend elsewhere)"
                ) from exc
            dc = datacube.Datacube(app=app)
        self.dc = dc
        self.product = product
        self.country = country_key(country)
        self.red, self.nir, self.scl = bands
        self.scl_keep = tuple(sorted(int(c) for c in scl_keep))
        self.min_valid_fraction = float(min_valid_fraction)
        self.resolution_m = float(resolution_m)
        if patch_url == "auto":
            try:
                import planetary_computer

                patch_url = planetary_computer.sign
            except ImportError:  # pragma: no cover - planetary-computer is a declared dependency
                patch_url = None
        self.patch_url = patch_url if callable(patch_url) else None
        self.last_run: dict[str, Any] = {}

    @staticmethod
    def _as_item(ds: Any) -> dict[str, Any]:
        """STAC-like dict view of a datacube Dataset (properties from the eo3 metadata document)."""
        doc = getattr(ds, "metadata_doc", None) or {}
        props = dict(doc.get("properties", {}) or {})
        if not props.get("datetime"):
            center = getattr(ds, "center_time", None)
            if center is not None:
                props["datetime"] = center.isoformat()
        geometry = None
        try:
            geometry = ds.extent.to_crs("EPSG:4326").json
        except Exception:  # noqa: BLE001 - footprint is optional
            geometry = None
        return {"id": str(getattr(ds, "id", "")), "properties": props, "geometry": geometry, "_dataset": ds}

    def _load(self, ds: Any, spatial: Mapping[str, Any], out_crs: str) -> xr.Dataset:
        kwargs: dict[str, Any] = dict(
            datasets=[ds],
            measurements=[self.red, self.nir, self.scl],
            output_crs=out_crs,
            resolution=(-self.resolution_m, self.resolution_m),
            resampling="nearest",
            **spatial,
        )
        if self.patch_url is not None:
            try:
                return self.dc.load(patch_url=self.patch_url, **kwargs)
            except TypeError:  # older datacube without patch_url
                log.warning("datacube.load() does not accept patch_url; loading unsigned URLs")
        return self.dc.load(**kwargs)

    def ndvi_timeseries(self, geometry: dict, start: date, end: date, max_cloud: float = 60) -> pd.DataFrame:
        """Field NDVI statistics per acquisition date via ``datacube.Datacube().load``."""
        t0 = time.perf_counter()
        d0, d1 = _as_date(start), _as_date(end)
        minx, miny, maxx, maxy = shape(geometry).bounds
        out_crs = utm_crs_for(geometry)
        spatial = {"x": (minx, maxx), "y": (miny, maxy), "crs": "EPSG:4326"}
        datasets = list(self.dc.find_datasets(product=self.product, time=(d0.isoformat(), d1.isoformat()), **spatial))
        run: dict[str, Any] = {"backend": "datacube", "product": self.product, "n_items_found": len(datasets)}
        items = filter_items_covering([self._as_item(ds) for ds in datasets], geometry)
        run["n_footprint_covering"] = len(items)
        items = dedupe_acquisitions(items)
        run["n_acquisitions"] = len(items)
        items = [it for it in items if _cloud_ok(it, max_cloud)]
        run["n_cloud_ok"] = len(items)
        geom = project_geometry(geometry, out_crs)
        records: list[dict[str, Any]] = []
        failures: list[dict[str, str]] = []
        for it in items:
            try:
                xx = self._load(it["_dataset"], spatial, out_crs)
                if xx is None or self.red not in getattr(xx, "data_vars", {}):
                    continue
                red = np.asarray(xx[self.red].squeeze(drop=True).values)
                nir = np.asarray(xx[self.nir].squeeze(drop=True).values)
                scl = np.asarray(xx[self.scl].squeeze(drop=True).values)
                if red.ndim != 2:
                    raise ValueError(f"expected one time slice, got shape {red.shape}")
                transform = _affine_from_xarray(xx[self.red])
                mask = field_mask(geom, red.shape, transform)
                offset, _ = boa_add_offset(it)
                stats = scene_ndvi_stats(red, nir, scl, mask, boa_offset=offset, scl_keep=self.scl_keep)
                records.append(_scene_record(it, stats, alignment="datacube"))
            except Exception as exc:  # noqa: BLE001 - isolate per-scene failures
                failures.append({"item_id": it["id"], "error": _redact(f"{type(exc).__name__}: {exc}")[:300]})
        df = _assemble(records, self.min_valid_fraction)
        run.update(n_failed=len(failures), failures=failures, n_rows=int(len(df)),
                   n_valid_scenes=int(df["ndvi_mean"].notna().sum()) if len(df) else 0,
                   runtime_s=round(time.perf_counter() - t0, 2))
        df.attrs["eo_run"] = run
        df.attrs["source"] = eo_source_ref(self.country, collection=self.product,
                                           retrieved_at=datetime.now(timezone.utc)).model_dump(mode="json")
        self.last_run = run
        return df


# --------------------------------------------------------------------------------------------------
# Raster export
# --------------------------------------------------------------------------------------------------
def export_cog(
    arr: xr.DataArray,
    path: str | os.PathLike[str],
    *,
    crs: Any | None = None,
    transform: Affine | Sequence[float] | None = None,
    nodata: float | int | None = None,
    compress: str = "DEFLATE",
    blocksize: int = 512,
    overview_resampling: str = "nearest",
) -> str:
    """Write a 2-D ``(y, x)`` or 3-D ``(band, y, x)`` DataArray as a Cloud Optimized GeoTIFF.

    Georeferencing is taken from the arguments, else from the odc-geo accessor (``arr.odc``), else from
    ``attrs`` (``crs``, ``transform``) / a ``spatial_ref`` coordinate, else the transform is derived from
    regular 1-D ``x``/``y`` pixel-centre coordinates. ``nodata`` defaults to ``attrs["nodata"]`` or
    ``attrs["_FillValue"]``. Uses the GDAL COG driver through rasterio.

    Returns:
        the written path as ``str``.
    """
    ydim, xdim = _xy_dims(arr)
    others = [d for d in arr.dims if d not in (ydim, xdim)]
    if len(others) > 1:
        raise ValueError(f"expected (y, x) or (band, y, x), got dims {arr.dims}")
    ordered = arr.transpose(*others, ydim, xdim)
    data = np.asarray(ordered.values)
    if data.ndim == 2:
        data = data[np.newaxis, ...]
    if data.dtype == bool:
        data = data.astype("uint8")
    crs = crs if crs is not None else _crs_from_xarray(arr)
    if crs is None:
        raise ValueError("export_cog: CRS unknown (pass crs= or set attrs['crs'])")
    if transform is None:
        transform = _affine_from_xarray(arr)
    elif not isinstance(transform, Affine):
        transform = Affine(*list(transform)[:6])
    if nodata is None:
        nodata = arr.attrs.get("nodata", arr.attrs.get("_FillValue", arr.encoding.get("_FillValue")))
    profile: dict[str, Any] = {
        "driver": "COG",
        "width": int(data.shape[2]),
        "height": int(data.shape[1]),
        "count": int(data.shape[0]),
        "dtype": str(data.dtype),
        "crs": rasterio.crs.CRS.from_user_input(crs.to_wkt() if hasattr(crs, "to_wkt") else crs),
        "transform": transform,
        "compress": compress,
        "blocksize": int(blocksize),
        "overview_resampling": overview_resampling,
        "BIGTIFF": "IF_SAFER",
    }
    if nodata is not None:
        profile["nodata"] = nodata
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.open(out, "w", **profile) as dst:
        dst.write(data)
        if others:
            names = [str(v) for v in ordered[others[0]].values]
            dst.descriptions = tuple(names)
        tags = {k: str(v) for k, v in arr.attrs.items()
                if isinstance(v, (str, int, float)) and k not in ("crs", "transform", "nodata", "_FillValue", "res")}
        if tags:
            dst.update_tags(**tags)
    return str(out)


# --------------------------------------------------------------------------------------------------
# CSV fixtures and field clips
# --------------------------------------------------------------------------------------------------
def write_ndvi_csv(df: pd.DataFrame, path: str | os.PathLike[str], meta: Mapping[str, Any] | None = None) -> str:
    """Write an NDVI time series as CSV (``date`` index, ISO dates) plus an optional ``.meta.json``."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    frame = df.copy()
    for c in ("ndvi_mean", "ndvi_p10", "ndvi_p90", "ndvi_median", "ndvi_std", "valid_fraction"):
        if c in frame:
            frame[c] = frame[c].astype("float64").round(4)
    frame.index = pd.DatetimeIndex(frame.index).strftime("%Y-%m-%d")
    frame.index.name = "date"
    frame.to_csv(out, lineterminator="\n")
    if meta is not None:
        with out.with_suffix(".meta.json").open("w", encoding="utf-8") as fh:
            json.dump(meta, fh, indent=2, default=str)
            fh.write("\n")
    return str(out)


def read_ndvi_csv(path: str | os.PathLike[str]) -> pd.DataFrame:
    """Read a CSV written by :func:`write_ndvi_csv` (DatetimeIndex ``date``, string id columns)."""
    df = pd.read_csv(path, dtype={c: str for c in _STR_COLUMNS}, keep_default_na=True)
    df["date"] = pd.to_datetime(df["date"], format="%Y-%m-%d")
    df = df.set_index("date")
    df.index.name = "date"
    return df


def ndvi_fixture_path(field_id: str) -> Path:
    """Path of the committed NDVI time series fixture of a demo field."""
    return Path(config.FIXTURE_DIR) / f"eo_ndvi_{field_id}.csv"


def load_ndvi_fixture(field_id: str) -> pd.DataFrame | None:
    """Committed NDVI time series of a demo field (see :func:`ndvi_fixture_path`), or None if absent."""
    path = ndvi_fixture_path(field_id)
    return read_ndvi_csv(path) if path.exists() else None


def save_field_clips(
    item: Mapping[str, Any],
    geometry: Mapping[str, Any],
    out_dir: str | os.PathLike[str],
    prefix: str = "eo_s2_clip",
    *,
    bands: Sequence[str] = ("B04", "B08", "SCL"),
    pad_m: float = 40.0,
    resolve: Callable[[str], str] | None = None,
) -> dict[str, str]:
    """Save small GeoTIFF clips (native resolution and grid) of a scene around a field.

    The clip extent is the padded field bounds snapped to the coarsest band grid, so the clips keep the
    original pixel alignment; reading them with :func:`read_field_window` reproduces the pixels of the
    full scene. Used to create offline test fixtures.
    """
    resolve = resolve or _pc_sign
    hrefs = {b: resolve(item["assets"][b]["href"]) for b in bands}
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    written: dict[str, str] = {}
    with rasterio.Env(**GDAL_ENV):
        srcs = {b: rasterio.open(hrefs[b]) for b in bands}
        try:
            coarse = max(bands, key=lambda b: abs(srcs[b].transform.a))
            src = srcs[coarse]
            geom = project_geometry(geometry, src.crs.to_wkt())
            minx, miny, maxx, maxy = geom.bounds
            win = _snap_window((minx - pad_m, miny - pad_m, maxx + pad_m, maxy + pad_m), src.transform, src.width,
                               src.height)
            if win is None:
                raise ValueError("field outside the scene")
            clip_bounds = window_bounds(win, src.transform)
            for b in bands:
                s = srcs[b]
                w = _integral_window(from_bounds(*clip_bounds, transform=s.transform))
                if w is None:
                    raise ValueError(f"band {b} grid is not aligned with {coarse}")
                arr = s.read(1, window=w)
                profile = {
                    "driver": "GTiff", "width": arr.shape[1], "height": arr.shape[0], "count": 1,
                    "dtype": arr.dtype.name, "crs": s.crs, "transform": s.window_transform(w),
                    "nodata": s.nodata, "compress": "DEFLATE",
                }
                path = out / f"{prefix}_{b}.tif"
                with rasterio.open(path, "w", **profile) as dst:
                    dst.write(arr, 1)
                written[b] = str(path)
        finally:
            for s in srcs.values():
                s.close()
    return written


# --------------------------------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------------------------------
def _field_and_country(field_id: str) -> tuple[Any, str]:
    field = config.FIELDS[field_id]
    site = config.SITES[field.site_id]
    return field, country_key(site.country)


def _cmd_ndvi(args: argparse.Namespace) -> int:
    field, country = _field_and_country(args.field)
    stac = NostradamusStac(stac_url_for(country))
    backend = StacEOBackend(stac, country=country, max_workers=args.workers, min_valid_fraction=args.min_valid_fraction,
                            measure_bytes=args.measure_bytes, strict=True)
    df = backend.ndvi_timeseries(field.geometry, _as_date(args.start), _as_date(args.end), max_cloud=args.max_cloud)
    run = df.attrs.get("eo_run", {})
    meta = {
        "description": "Field-mean Sentinel-2 L2A NDVI per acquisition (SCL 4/5 mask, BOA offset handled per "
                       "processing baseline), produced by agroduet.data.eo_backends.StacEOBackend.",
        "field_id": field.id,
        "field_name": field.name,
        "field_geometry": field.geometry,
        "field_note": "Demo geometry from config.FIELDS: an approximate placeholder near the DLG site; the "
                      "real plot geometry is provided at Sprint 1 onboarding, so the NDVI reflects whatever "
                      "land cover lies inside this polygon.",
        "start": args.start,
        "end": args.end,
        "max_cloud": args.max_cloud,
        "min_valid_fraction": args.min_valid_fraction,
        "scl_keep": list(SCL_KEEP_DEFAULT),
        "algo_version": ALGO_VERSION,
        "agroduet_version": AGRODUET_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": df.attrs.get("source"),
        "run": run,
        "columns": {
            "ndvi_mean/ndvi_p10/ndvi_p90/ndvi_median/ndvi_std": "NDVI statistics over valid field pixels; NaN "
                                                                "when valid_fraction < min_valid_fraction",
            "valid_fraction": "valid (SCL 4/5, not no-data, positive reflectance) / field pixels",
            "n_valid/n_pixels": "valid pixels / field pixels (10 m pixel centres inside the polygon)",
            "cloud_cover": "scene-level eo:cloud_cover (%) of the tile",
            "processing_baseline/boa_offset": "ESA processing baseline and BOA_ADD_OFFSET applied",
            "scl_counts": "SCL class histogram inside the field, 'class:count;...'",
        },
    }
    write_ndvi_csv(df, args.out, meta=meta)
    print(json.dumps({k: v for k, v in run.items() if k != "failures"}, indent=2, default=str))
    if run.get("failures"):
        meta_path = Path(args.out).with_suffix(".meta.json")
        print(f"{len(run['failures'])} scene(s) failed; see {meta_path}", file=sys.stderr)
    return 0


def _cmd_fixture(args: argparse.Namespace) -> int:
    field, country = _field_and_country(args.field)
    stac = NostradamusStac(stac_url_for(country))
    backend = StacEOBackend(stac, country=country)
    day = _as_date(args.date)
    items = backend.discover(field.geometry, day, day, max_cloud=None)
    if not items:
        print(f"no scene covering {field.id} on {day}", file=sys.stderr)
        return 1
    item = items[0]
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    item_path = out / args.item_name
    with item_path.open("w", encoding="utf-8") as fh:
        json.dump(item, fh, indent=1)
        fh.write("\n")
    clips = save_field_clips(item, field.geometry, out, args.prefix, pad_m=args.pad_m)
    info = {"item_id": item["id"], "datetime": item["properties"].get("datetime"), "field_id": field.id,
            "pad_m": args.pad_m, "item_json": item_path.as_posix(),
            "clips": {b: Path(p).as_posix() for b, p in clips.items()},
            "note": "Clips of the real scene at native resolution/grid for offline tests (unsigned item JSON)."}
    with (out / f"{args.prefix}.meta.json").open("w", encoding="utf-8") as fh:
        json.dump(info, fh, indent=2)
        fh.write("\n")
    print(json.dumps(info, indent=2))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Command-line entry point (``python -m agroduet.data.eo_backends --help``)."""
    parser = argparse.ArgumentParser(prog="python -m agroduet.data.eo_backends",
                                     description="AgroDuet EO tools (NOSTRADAMUS Data Cube STAC)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("ndvi", help="field NDVI time series -> CSV + .meta.json")
    p.add_argument("--field", default="dlg-ww-01", choices=sorted(config.FIELDS))
    p.add_argument("--start", default="2020-01-01")
    p.add_argument("--end", default="2024-12-31")
    p.add_argument("--max-cloud", type=float, default=40.0)
    p.add_argument("--min-valid-fraction", type=float, default=0.5)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--measure-bytes", action="store_true", help="count COG bytes requested (GDAL debug parsing)")
    p.add_argument("--out", required=True)
    p.set_defaults(func=_cmd_ndvi)
    f = sub.add_parser("fixture", help="save one STAC item JSON + tiny GeoTIFF clips for offline tests")
    f.add_argument("--field", default="dlg-ww-01", choices=sorted(config.FIELDS))
    f.add_argument("--date", required=True, help="acquisition date YYYY-MM-DD")
    f.add_argument("--out-dir", required=True)
    f.add_argument("--prefix", default="eo_s2_clip")
    f.add_argument("--item-name", default="eo_stac_item_s2_l2a.json")
    f.add_argument("--pad-m", type=float, default=40.0)
    f.set_defaults(func=_cmd_fixture)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    return int(args.func(args))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
