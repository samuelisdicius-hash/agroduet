# SPDX-License-Identifier: Apache-2.0
"""Adapter for NOSTRADAMUS Module 4 (M4) pest/disease risk rasters.

M4 models are proprietary to ECoE; AgroDuet only **consumes** their outputs. Expected product (per
the Open Call description; exact file layout to be confirmed at onboarding): a daily GeoTIFF at 10 m
resolution in EPSG:4326 with risk values either in 0..1 or in 0..100 (%).

Assumptions (documented, to be replaced by the real M4 product specification in Sprint 1-2):

* one disease per file (band 1) unless the band descriptions or band tags name the disease (e.g.
  ``"septoria_tritici"``) - then that band is used;
* scale detection: band/dataset tag ``units``/``unit``/``scale`` containing ``%``/``percent`` or an
  integer data type -> values are percent; otherwise the band maximum (from a decimated read) > 1
  -> percent; otherwise 0..1;
* the field value is the mean over pixels whose centres fall inside the field polygon; tiny fields
  without any pixel centre inside fall back to all touched pixels.

Remote rasters are read through GDAL (``https://`` -> ``/vsicurl/``), so a COG URL works without a
download. Every failure that means "M4 not available for this field" returns ``None`` (the engine
then keeps the AgroDuet rule score); errors are logged, never raised for I/O problems.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import numpy as np
import rasterio
from rasterio.errors import RasterioError
from rasterio.features import geometry_mask
from rasterio.transform import Affine
from rasterio.warp import transform_geom
from rasterio.windows import Window
from rasterio.windows import from_bounds as window_from_bounds
from shapely.geometry import shape

log = logging.getLogger(__name__)

M4_CRS = "EPSG:4326"
PIXEL_DEG_LAT = 0.00009            # ~10 m in latitude
NODATA = -9999.0


def _band_for_disease(src: rasterio.io.DatasetReader, disease: str) -> int | None:
    """1-based band index whose description/tags name ``disease``; None if not found."""
    key = disease.lower()
    for i in range(1, src.count + 1):
        desc = (src.descriptions[i - 1] or "").lower()
        tags = {k.lower(): str(v).lower() for k, v in src.tags(i).items()}
        if key == desc or key in tags.values() or tags.get("disease") == key:
            return i
    return None


def _is_percent(src: rasterio.io.DatasetReader, band: int) -> bool:
    """Decide whether band values are 0..100 (see module docstring)."""
    tags = {k.lower(): str(v).lower() for k, v in {**src.tags(), **src.tags(band)}.items()}
    for k in ("units", "unit", "scale"):
        v = tags.get(k, "")
        if "%" in v or "percent" in v:
            return True
        if v in ("1", "0-1", "0..1", "fraction", "probability"):
            return False
    if np.issubdtype(np.dtype(src.dtypes[band - 1]), np.integer):
        return True
    step = max(1, max(src.width, src.height) // 512)
    arr = src.read(band, out_shape=(max(1, src.height // step), max(1, src.width // step)), masked=True)
    vals = arr.compressed() if np.ma.isMaskedArray(arr) else np.asarray(arr).ravel()
    vals = vals[np.isfinite(vals)]
    return bool(vals.size and float(vals.max()) > 1.0 + 1e-6)


def field_risk_from_m4(raster_path_or_url: str, geometry: dict[str, Any], disease: str) -> float | None:
    """Mean M4 risk (0..1) of ``disease`` over the GeoJSON ``geometry`` (EPSG:4326).

    Returns ``None`` when the raster cannot be read, does not overlap the field, has no valid
    pixels there, or is multi-band without a band for ``disease``.
    """
    src_path = str(raster_path_or_url)
    try:
        with rasterio.open(src_path) as src:
            band = _band_for_disease(src, disease)
            if band is None:
                if src.count == 1:
                    band = 1
                else:
                    log.warning("M4 raster %s has %d bands and none named %s", src_path, src.count, disease)
                    return None
            geom = geometry
            if src.crs is not None and src.crs.to_string() != M4_CRS:
                geom = transform_geom(M4_CRS, src.crs, geometry)
            minx, miny, maxx, maxy = shape(geom).bounds
            l, b, r, t = src.bounds
            if maxx < l or minx > r or maxy < b or miny > t:
                log.info("field outside M4 raster %s", src_path)
                return None
            fwin = window_from_bounds(max(minx, l), max(miny, b), min(maxx, r), min(maxy, t), src.transform)
            # integer window padded by one pixel (boundary pixels for the all_touched fallback)
            col0 = max(int(np.floor(fwin.col_off)) - 1, 0)
            row0 = max(int(np.floor(fwin.row_off)) - 1, 0)
            col1 = min(int(np.ceil(fwin.col_off + fwin.width)) + 1, src.width)
            row1 = min(int(np.ceil(fwin.row_off + fwin.height)) + 1, src.height)
            if col1 <= col0 or row1 <= row0:
                return None
            win = Window(col0, row0, col1 - col0, row1 - row0)
            data = src.read(band, window=win, masked=True).astype("float64")
            wtransform = src.window_transform(win)
            percent = _is_percent(src, band)
    except (RasterioError, OSError, ValueError) as exc:
        log.warning("cannot read M4 raster %s: %s", src_path, exc)
        return None
    valid = ~np.ma.getmaskarray(data) & np.isfinite(np.ma.getdata(data))
    values = None
    for all_touched in (False, True):
        inside = geometry_mask([geom], out_shape=data.shape, transform=wtransform, invert=True,
                               all_touched=all_touched)
        sel = inside & valid
        if sel.any():
            values = np.ma.getdata(data)[sel]
            break
    if values is None:
        return None
    mean = float(values.mean())
    if percent:
        mean /= 100.0
    return float(min(max(mean, 0.0), 1.0))


def write_mock_m4_raster(path: str, bbox: tuple[float, float, float, float], value: float, *,
                         percent: bool = False, disease: str | None = None,
                         gradient: bool = False, nodata_fraction: float = 0.0) -> str:
    """Write a mock M4-style GeoTIFF (EPSG:4326, ~10 m, float32) covering ``bbox`` (minx, miny, maxx,
    maxy) filled with ``value`` (0..1; written x100 when ``percent``). The grid starts at the
    north-west corner with exact ~10 m pixels, so it may extend slightly beyond ``bbox`` (east/south).

    ``gradient=True`` writes a west-east ramp from 0 to ``2*value`` (mean ~ ``value``) to test the
    polygon masking; ``nodata_fraction`` sets that share of the westernmost columns to nodata.
    Test/demo helper only - not M4 output.
    """
    minx, miny, maxx, maxy = bbox
    if not (maxx > minx and maxy > miny):
        raise ValueError("bbox must be (minx, miny, maxx, maxy) with max > min")
    mid_lat = (miny + maxy) / 2.0
    px_lon = PIXEL_DEG_LAT / max(np.cos(np.radians(mid_lat)), 0.1)
    width = max(1, int(np.ceil((maxx - minx) / px_lon)))
    height = max(1, int(np.ceil((maxy - miny) / PIXEL_DEG_LAT)))
    if gradient:
        ramp = np.linspace(0.0, 2.0 * value, width, dtype="float64")
        arr = np.tile(ramp, (height, 1))
    else:
        arr = np.full((height, width), float(value), dtype="float64")
    if percent:
        arr = arr * 100.0
    arr = arr.astype("float32")
    if nodata_fraction > 0:
        arr[:, : int(round(width * nodata_fraction))] = NODATA
    transform = Affine(px_lon, 0.0, minx, 0.0, -PIXEL_DEG_LAT, maxy)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    profile = {"driver": "GTiff", "height": height, "width": width, "count": 1, "dtype": "float32",
               "crs": M4_CRS, "transform": transform, "nodata": NODATA, "compress": "deflate"}
    with rasterio.open(path, "w", **profile) as dst:
        dst.write(arr, 1)
        dst.update_tags(source="agroduet-mock-m4 (NOT NOSTRADAMUS output)",
                        units="percent" if percent else "0-1")
        if disease:
            dst.set_band_description(1, disease)
            dst.update_tags(1, disease=disease)
    return str(path)
