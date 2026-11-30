# SPDX-License-Identifier: Apache-2.0
"""Tests for role B3: NOSTRADAMUS Data Cube STAC discovery and field NDVI time series.

Offline tests use synthetic arrays/rasters, ``httpx.MockTransport`` and real fixtures saved from the
NOSTRADAMUS Germany Data Cube (``tests/fixtures/eo_*``: one STAC item, GeoTIFF clips of its B04/B08/SCL
assets around the demo field, and the 2020-2024 NDVI time series of field dlg-ww-01).
Tests marked ``network`` query the live NOSTRADAMUS STAC / Planetary Computer.
"""
from __future__ import annotations

import copy
import importlib.util
import json
import logging
import math
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
import pytest
import rasterio
import xarray as xr
from affine import Affine
from pyproj import Transformer
from shapely.geometry import box, mapping, shape

from agroduet import config
from agroduet.data import eo_backends as eob
from agroduet.data import stac_eo
from agroduet.data.eo_backends import (
    ALGO_VERSION,
    COLUMNS,
    GDAL_ENV,
    NDVI_COLUMNS,
    DatacubeEOBackend,
    EOBackend,
    EODataUnavailable,
    StacEOBackend,
    export_cog,
    parse_boa_add_offsets,
    read_field_window,
    read_ndvi_csv,
    scene_ndvi_stats,
    utm_crs_for,
    write_ndvi_csv,
)
from agroduet.data.stac_eo import (
    NostradamusStac,
    StacError,
    StacOfflineError,
    boa_add_offset,
    dedupe_acquisitions,
    eo_source_ref,
    filter_items_covering,
    item_datetime,
    item_summary,
    processing_baseline,
)

FIX = Path(__file__).resolve().parent / "fixtures"
ITEM_FIXTURE = FIX / "eo_stac_item_s2_l2a.json"
CLIP_FIXTURES = {b: FIX / f"eo_s2_clip_{b}.tif" for b in ("B04", "B08", "SCL")}
NDVI_FIXTURE = FIX / "eo_ndvi_dlg-ww-01.csv"
FIELD = config.FIELDS["dlg-ww-01"]
BASE = "https://stac.example.test/explorer/stac"
FIELD_BBOX_PARAM = "11.701,51.8095,11.70536,51.81175"

# Footprints: one covering the DLG demo field, one west of it (like relative orbit 108 of tile 32UPC).
COVERING = mapping(box(10.4, 51.3, 11.9, 52.4))
WEST = mapping(box(10.4, 51.3, 11.5, 52.4))


def _item(iid: str, when: str = "2024-05-15T10:15:59.024Z", *, baseline: str | None = "05.10", orbit: int = 65,
          cloud: float | None = 5.0, platform: str = "Sentinel-2B", tile: str = "32UPC", geometry: dict | None = None,
          generation: str = "2024-05-15T12:00:00Z") -> dict:
    props = {"datetime": when, "sat:relative_orbit": orbit, "platform": platform, "s2:mgrs_tile": tile,
             "s2:generation_time": generation, "odc:product": "s2_l2a"}
    if baseline is not None:
        props["s2:processing_baseline"] = baseline
    if cloud is not None:
        props["eo:cloud_cover"] = cloud
    return {"type": "Feature", "stac_version": "1.1.0", "id": iid, "geometry": geometry or COVERING,
            "properties": props, "assets": {}, "links": [], "collection": "sentinel-2-l2a"}


def _page(features: list[dict], next_href: str | None = None, matched: int | None = None) -> dict:
    links = [{"rel": "search", "href": "http://stac.example.test/explorer/stac/search", "method": "GET"}]
    if next_href:
        links.insert(0, {"rel": "next", "href": next_href, "method": "GET", "type": "application/geo+json"})
    body = {"type": "FeatureCollection", "features": features, "links": links, "numberReturned": len(features)}
    if matched is not None:
        body["numberMatched"] = matched
    return body


def _failing_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - must not be reached
        raise AssertionError(f"unexpected network call {request.url}")

    return httpx.MockTransport(handler)


# ==================================================================================================
# STAC client: paging, redirects, cache, retries
# ==================================================================================================
def test_search_follows_redirect_and_next_links_and_caches(tmp_path: Path) -> None:
    a, b, c = _item("a"), _item("b", "2024-05-18T10:25:59Z"), _item("c", "2024-05-20T10:20:21Z")
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.path.endswith("/collections/s2_l2a/items"):
            assert request.url.params["bbox"] == FIELD_BBOX_PARAM
            assert request.url.params["datetime"] == "2024-05-01T00:00:00Z/2024-05-31T23:59:59Z"
            assert request.url.params["limit"] == "2"
            # live server: 302 to /search?collection=... (absolute http:// location)
            return httpx.Response(302, headers={"Location": "https://stac.example.test/explorer/stac/search?"
                                                            "collection=s2_l2a&limit=2"})
        if request.url.path.endswith("/search"):
            if request.url.params.get("_o") is None:
                return httpx.Response(200, json=_page(
                    [a, b], next_href="http://stac.example.test/explorer/stac/search?collections=s2_l2a&limit=2&_o=2",
                    matched=3))
            if request.url.params.get("_o") == "2":
                return httpx.Response(200, json=_page([b, c], matched=3))  # b repeated: must be de-duplicated
        return httpx.Response(404)

    stac = NostradamusStac(BASE, transport=httpx.MockTransport(handler), cache_dir=tmp_path, offline=False)
    items = stac.search("s2_l2a", FIELD.geometry, date(2024, 5, 1), date(2024, 5, 31), limit=2)
    assert [i["id"] for i in items] == ["a", "b", "c"]
    assert stac.last_search == {"pages": 2, "items": 3, "matched": 3}
    assert len(calls) == 3
    assert all(u.startswith("https://") for u in calls), "http:// next link must be rewritten to https://"
    assert len(list(stac.cache_dir.glob("*.json"))) == 2  # one entry per page

    # Offline: the same query is answered from the on-disk cache, no network.
    offline = NostradamusStac(BASE, transport=_failing_transport(), cache_dir=tmp_path, offline=True)
    again = offline.search("s2_l2a", FIELD.geometry, date(2024, 5, 1), date(2024, 5, 31), limit=2)
    assert [i["id"] for i in again] == ["a", "b", "c"]
    assert offline.stats["cache_hits"] == 2 and offline.stats["requests"] == 0


def test_search_max_items_and_bbox_tuple(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["bbox"] == "1,2,3,4"
        return httpx.Response(200, json=_page([_item("x"), _item("y", "2024-05-16T10:00:00Z")]))

    stac = NostradamusStac(BASE, transport=httpx.MockTransport(handler), cache_dir=tmp_path, offline=False)
    assert [i["id"] for i in stac.search("s2_l2a", (1, 2, 3, 4), "2024-05-01", "2024-05-31", max_items=1)] == ["x"]


def test_retries_transient_errors_then_succeeds(tmp_path: Path) -> None:
    responses = iter([httpx.Response(503), httpx.Response(429, headers={"Retry-After": "0"}),
                      httpx.Response(200, json={"collections": [{"id": "s2_l2a"}], "links": []})])
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url)
        return next(responses)

    stac = NostradamusStac(BASE, transport=httpx.MockTransport(handler), cache_dir=tmp_path, backoff_s=0, retries=3,
                           offline=False)
    assert [c["id"] for c in stac.collections()] == ["s2_l2a"]
    assert len(calls) == 3 and stac.stats["retries"] == 2


def test_gives_up_after_retries_and_does_not_retry_client_errors(tmp_path: Path) -> None:
    calls = []

    def always_503(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(503)

    stac = NostradamusStac(BASE, transport=httpx.MockTransport(always_503), cache_dir=tmp_path, backoff_s=0, retries=1,
                           offline=False)
    with pytest.raises(StacError):
        stac.collections()
    assert len(calls) == 2
    assert not list(stac.cache_dir.glob("*.json")), "errors must not be cached"

    calls.clear()

    def not_found(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(404, text="nope")

    stac = NostradamusStac(BASE, transport=httpx.MockTransport(not_found), cache_dir=tmp_path, backoff_s=0, retries=3,
                           offline=False)
    with pytest.raises(StacError, match="404"):
        stac.collections()
    assert len(calls) == 1


def test_transport_errors_are_retried(tmp_path: Path) -> None:
    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        if len(attempts) < 2:
            raise httpx.ConnectTimeout("simulated outage", request=request)
        return httpx.Response(200, json={"collections": [], "links": []})

    stac = NostradamusStac(BASE, transport=httpx.MockTransport(handler), cache_dir=tmp_path, backoff_s=0, offline=False)
    assert stac.collections() == []
    assert len(attempts) == 2


def test_stale_cache_is_served_when_refresh_fails(tmp_path: Path) -> None:
    today = datetime.now(timezone.utc).date()  # recent range -> subject to recent_ttl_hours

    ok = httpx.MockTransport(lambda r: httpx.Response(200, json=_page([_item("fresh")])))
    NostradamusStac(BASE, transport=ok, cache_dir=tmp_path, offline=False).search("s2_l2a", (1, 2, 3, 4), today, today)

    down = httpx.MockTransport(lambda r: httpx.Response(502))
    stac = NostradamusStac(BASE, transport=down, cache_dir=tmp_path, recent_ttl_hours=0, backoff_s=0, retries=0,
                           offline=False)
    items = stac.search("s2_l2a", (1, 2, 3, 4), today, today)
    assert [i["id"] for i in items] == ["fresh"]
    assert stac.stats["stale_hits"] == 1


def test_disk_cache_is_capped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression (review 2026-11-30): one cache file per distinct URL without eviction let anonymous
    scene searches with many date ranges grow the cache without bound."""
    import os
    import time as _time

    monkeypatch.setenv("AGRODUET_STAC_CACHE_MAX_FILES", "3")
    ok = httpx.MockTransport(lambda r: httpx.Response(200, json=_page([_item("x")])))
    stac = NostradamusStac(BASE, transport=ok, cache_dir=tmp_path, offline=False)
    for day in range(1, 7):
        stac.search("s2_l2a", (1, 2, 3, 4), f"2023-01-0{day}", f"2023-01-0{day}")
        _time.sleep(0.02)                                  # distinct modification times
    files = [f for f in os.listdir(stac.cache_dir) if f.endswith(".json")]
    assert len(files) == 3
    monkeypatch.setenv("AGRODUET_STAC_CACHE_MAX_FILES", "0")
    monkeypatch.setenv("AGRODUET_STAC_CACHE_MAX_MB", "0.000001")       # ~1 byte: everything goes
    stac.search("s2_l2a", (1, 2, 3, 4), "2023-02-01", "2023-02-01")
    assert [f for f in os.listdir(stac.cache_dir) if f.endswith(".json")] == []


def test_offline_cache_miss_raises_and_env_switch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stac = NostradamusStac(BASE, transport=_failing_transport(), cache_dir=tmp_path, offline=True)
    with pytest.raises(StacOfflineError):
        stac.collections()
    monkeypatch.setenv("AGRODUET_OFFLINE", "1")
    assert NostradamusStac(BASE, cache_dir=tmp_path).offline is True
    monkeypatch.setenv("AGRODUET_OFFLINE", "0")
    assert NostradamusStac(BASE, cache_dir=tmp_path, offline=False).offline is False


def test_search_input_validation(tmp_path: Path) -> None:
    stac = NostradamusStac(BASE, transport=_failing_transport(), cache_dir=tmp_path)
    with pytest.raises(ValueError):
        stac.search("s2_l2a/../x", (1, 2, 3, 4), "2024-01-01", "2024-01-02")
    with pytest.raises(ValueError):
        stac.search("s2_l2a", (1, 2, 3, 4), "2024-01-02", "2024-01-01")
    with pytest.raises(ValueError):
        stac.search("s2_l2a", (3, 2, 1, 4), "2024-01-01", "2024-01-02")


def test_post_next_link_is_not_followed(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = _page([_item("only")])
        body["links"].insert(0, {"rel": "next", "href": BASE + "/search", "method": "POST", "body": {"token": "t"}})
        return httpx.Response(200, json=body)

    stac = NostradamusStac(BASE, transport=httpx.MockTransport(handler), cache_dir=tmp_path, offline=False)
    assert [i["id"] for i in stac.search("s2_l2a", (1, 2, 3, 4), "2024-01-01", "2024-01-02")] == ["only"]


def test_canonical_url_ignores_param_order_and_scheme() -> None:
    a = stac_eo._canonical_url("http://H.example/s?b=2&a=1")
    b = stac_eo._canonical_url("https://h.example/s?a=1&b=2")
    assert a == b


# ==================================================================================================
# Sentinel-2 item metadata
# ==================================================================================================
@pytest.mark.parametrize(
    ("props", "expected"),
    [
        ({"s2:processing_baseline": "05.11"}, (-1000, "processing_baseline")),
        ({"s2:processing_baseline": "04.00"}, (-1000, "processing_baseline")),
        ({"s2:processing_baseline": "03.00"}, (0, "processing_baseline")),
        ({"s2:processing_baseline": "02.12"}, (0, "processing_baseline")),
        ({"s2:product_uri": "S2B_MSIL2A_20220301T102029_N0400_R065_T32UPC_20220301T130000.SAFE"},
         (-1000, "processing_baseline")),
        ({"s2:product_uri": "S2B_MSIL2A_20210301T102029_N0300_R065_T32UPC_20210301T130000.SAFE"},
         (0, "processing_baseline")),
        ({"datetime": "2022-02-01T10:00:00Z"}, (-1000, "acquisition_date_assumed")),
        ({"datetime": "2021-06-01T10:00:00Z"}, (0, "acquisition_date_assumed")),
        ({"s2:processing_baseline": "05.10", "earthsearch:boa_offset_applied": True}, (0, "harmonized")),
    ],
)
def test_boa_add_offset_rules(props: dict, expected: tuple[int, str]) -> None:
    assert boa_add_offset({"properties": props}) == expected


def test_processing_baseline_parsing() -> None:
    assert processing_baseline({"properties": {"s2:processing_baseline": "05.10"}}) == (5, 10)
    assert processing_baseline({"properties": {"s2:processing_baseline": "bogus"}}) is None
    assert processing_baseline({"properties": {}}) is None


def test_parse_boa_add_offsets_from_product_metadata() -> None:
    xml = """<Product_Image_Characteristics><QUANTIFICATION_VALUES_LIST>
      <BOA_QUANTIFICATION_VALUE unit="none">10000</BOA_QUANTIFICATION_VALUE></QUANTIFICATION_VALUES_LIST>
      <BOA_ADD_OFFSET_VALUES_LIST>
        <BOA_ADD_OFFSET band_id="0">-1000</BOA_ADD_OFFSET>
        <BOA_ADD_OFFSET band_id="3">-1000</BOA_ADD_OFFSET>
        <BOA_ADD_OFFSET band_id="7">-1000</BOA_ADD_OFFSET>
      </BOA_ADD_OFFSET_VALUES_LIST></Product_Image_Characteristics>"""
    assert parse_boa_add_offsets(xml) == {"B01": -1000, "B04": -1000, "B08": -1000}
    assert parse_boa_add_offsets("<Product_Image_Characteristics/>") == {}


def test_dedupe_keeps_newest_processing_baseline() -> None:
    old = _item("orig", baseline="04.00", generation="2022-03-01T00:00:00Z")
    new = _item("repro", baseline="05.10", generation="2024-08-01T00:00:00Z")
    other_day = _item("next", "2024-05-20T10:20:21Z")
    other_orbit_same_time = _item("r108", orbit=108)
    out = dedupe_acquisitions([old, other_day, new, other_orbit_same_time])
    assert [i["id"] for i in out] == ["repro", "next", "r108"]


def test_footprint_filter_drops_scenes_that_miss_the_field() -> None:
    items = [_item("covers"), _item("west", geometry=WEST, orbit=108),
             {"id": "bbox-only", "bbox": [11.0, 51.0, 12.0, 52.0], "properties": {}},
             {"id": "bbox-3d-west", "bbox": [10.0, 51.0, 0, 11.0, 52.0, 0], "properties": {}},
             {"id": "unknown", "properties": {}}]
    assert [i["id"] for i in filter_items_covering(items, FIELD.geometry)] == ["covers", "bbox-only", "unknown"]


def test_scene_summaries(tmp_path: Path) -> None:
    feats = [_item("covers", cloud=10), _item("west", geometry=WEST, orbit=108),
             _item("dup-old", baseline="04.00"), _item("cloudy", "2024-05-20T10:20:21Z", cloud=90)]
    stac = NostradamusStac(BASE, transport=httpx.MockTransport(lambda r: httpx.Response(200, json=_page(feats))),
                           cache_dir=tmp_path, offline=False)
    out = stac.scene_summaries(FIELD.geometry, "2024-05-01", "2024-05-31", max_cloud=60)
    assert [s["id"] for s in out] == ["covers"]
    assert out[0]["boa_add_offset"] == -1000 and out[0]["processing_baseline"] == "05.10"


@pytest.mark.skipif(not ITEM_FIXTURE.exists(), reason="real STAC item fixture not generated yet")
def test_item_summary_of_real_item_fixture() -> None:
    item = json.loads(ITEM_FIXTURE.read_text(encoding="utf-8"))
    s = item_summary(item, base_url=config.NOSTRADAMUS_DC_STAC["germany"])
    assert s["collection"] == "s2_l2a" and s["mgrs_tile"] == "32UPC"
    assert s["has_ndvi_bands"] is True
    assert s["stac_item_url"].startswith("https://germany-dc.nostradamus-platform.eu/")
    assert s["boa_add_offset"] == boa_add_offset(item)[0]
    assert s["date"] == item_datetime(item).date().isoformat()
    # fixture must be unsigned (no SAS token) - it is committed to a public repository
    assert all("sig=" not in a["href"] for a in item["assets"].values())


def test_eo_source_ref() -> None:
    ref = eo_source_ref("DE")
    assert ref.id == "nostradamus-germany-dc-s2_l2a"
    assert ref.url == config.NOSTRADAMUS_DC_STAC["germany"]
    assert ref.nostradamus_component == "Data Cube"
    # NDVI is derived (modified) data: Copernicus attribution form "Contains modified Copernicus Sentinel data"
    assert ref.license.startswith("Contains modified Copernicus Sentinel data")
    assert eo_source_ref("cyprus").url == config.NOSTRADAMUS_DC_STAC["cyprus"]
    assert eo_source_ref("SI").url.startswith("https://slovenia-dc.")
    with pytest.raises(ValueError):
        eo_source_ref("XX")


# ==================================================================================================
# Pixel logic: SCL mask, BOA offset, statistics
# ==================================================================================================
def test_scl_mask_keeps_only_vegetation_and_bare_soil() -> None:
    scl = np.arange(12, dtype="uint8").reshape(3, 4)  # one pixel per SCL class 0..11
    red = np.full((3, 4), 2500, dtype="uint16")       # 0.15 reflectance after the -1000 offset
    nir = np.full((3, 4), 5000, dtype="uint16")       # 0.40
    s = scene_ndvi_stats(red, nir, scl, np.ones((3, 4), bool), boa_offset=-1000)
    assert s["n_pixels"] == 12 and s["n_valid"] == 2           # classes 4 and 5 only
    assert s["n_nodata"] == 1                                  # class 0
    assert s["n_masked_scl"] == 9                              # 1, 2, 3, 6, 7, 8, 9, 10, 11
    assert s["valid_fraction"] == pytest.approx(2 / 12)
    assert s["ndvi_mean"] == pytest.approx((0.40 - 0.15) / (0.40 + 0.15))
    assert s["scl_counts"] == {i: 1 for i in range(12)}
    s_custom = scene_ndvi_stats(red, nir, scl, np.ones((3, 4), bool), boa_offset=-1000, scl_keep=(4,))
    assert s_custom["n_valid"] == 1


def test_boa_offset_is_applied_before_ndvi() -> None:
    red, nir = np.array([[2500]], "uint16"), np.array([[5000]], "uint16")
    scl, m = np.array([[4]], "uint8"), np.array([[True]])
    with_offset = scene_ndvi_stats(red, nir, scl, m, boa_offset=-1000)["ndvi_mean"]
    without = scene_ndvi_stats(red, nir, scl, m, boa_offset=0)["ndvi_mean"]
    assert with_offset == pytest.approx(0.25 / 0.55)   # (0.40 - 0.15) / (0.40 + 0.15)
    assert without == pytest.approx(2500 / 7500)       # ignoring the offset would bias NDVI low


def test_nodata_and_non_positive_reflectance_are_excluded() -> None:
    red = np.array([[0, 900, 2500, 2500]], "uint16")   # DN 0 = no data; 900-1000 < 0 after offset
    nir = np.array([[5000, 5000, 5000, 0]], "uint16")
    s = scene_ndvi_stats(red, nir, np.array([[4, 4, 4, 5]], "uint8"), np.ones((1, 4), bool), boa_offset=-1000)
    assert (s["n_nodata"], s["n_nonpositive"], s["n_valid"]) == (2, 1, 1)


def test_field_mask_and_percentiles() -> None:
    nir = np.array([[3000, 4000, 5000, 6000], [7000, 8000, 9000, 9999]], "uint16")
    red = np.full_like(nir, 2000)
    scl = np.full(nir.shape, 4, "uint8")
    mask = np.array([[True, True, True, True], [True, True, True, False]])
    s = scene_ndvi_stats(red, nir, scl, mask, boa_offset=0)
    r, n = red[mask] / 1e4, nir[mask] / 1e4
    ndvi = (n - r) / (n + r)
    assert s["n_pixels"] == 7
    assert s["ndvi_mean"] == pytest.approx(ndvi.mean())
    assert s["ndvi_p10"] == pytest.approx(np.percentile(ndvi, 10))
    assert s["ndvi_p90"] == pytest.approx(np.percentile(ndvi, 90))
    assert s["ndvi_p10"] <= s["ndvi_median"] <= s["ndvi_p90"]


def test_no_valid_pixel_gives_nan_and_shape_mismatch_raises() -> None:
    a = np.full((2, 2), 3000, "uint16")
    s = scene_ndvi_stats(a, a, np.full((2, 2), 9, "uint8"), np.ones((2, 2), bool))
    assert s["valid_fraction"] == 0 and math.isnan(s["ndvi_mean"]) and math.isnan(s["ndvi_p90"])
    with pytest.raises(ValueError):
        scene_ndvi_stats(a, a[:1], a, np.ones((2, 2), bool))


def test_utm_zone() -> None:
    assert utm_crs_for(FIELD.geometry) == "EPSG:32632"
    assert utm_crs_for(config.FIELDS["ach-wb-01"].geometry) == "EPSG:32636"
    assert utm_crs_for({"type": "Point", "coordinates": [-58.4, -34.6]}) == "EPSG:32721"


# ==================================================================================================
# Windowed raster reads (synthetic GeoTIFFs in the Sentinel-2 grid layout)
# ==================================================================================================
X0, Y0 = 600000.0, 5800020.0  # origin of tile 32UPC


def _write(path: Path, arr: np.ndarray, transform: Affine) -> str:
    with rasterio.open(path, "w", driver="GTiff", width=arr.shape[1], height=arr.shape[0], count=1,
                       dtype=arr.dtype.name, crs="EPSG:32632", transform=transform, nodata=0) as dst:
        dst.write(arr, 1)
    return str(path)


def _utm_rect_as_lonlat(x0: float, y0: float, x1: float, y1: float) -> dict:
    to_ll = Transformer.from_crs("EPSG:32632", "EPSG:4326", always_xy=True)
    ring = [to_ll.transform(x, y) for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0))]
    return {"type": "Polygon", "coordinates": [[list(p) for p in ring]]}


@pytest.fixture()
def synthetic_scene(tmp_path: Path) -> dict:
    rows, cols = np.mgrid[0:40, 0:40]
    red = (2000 + cols).astype("uint16")
    nir = (5000 + 10 * rows).astype("uint16")
    scl20 = ((np.mgrid[0:20, 0:20][0] * 20 + np.mgrid[0:20, 0:20][1]) % 12).astype("uint8")
    t10 = Affine(10, 0, X0, 0, -10, Y0)
    return {
        "red": red, "nir": nir, "scl20": scl20,
        "B04": _write(tmp_path / "B04.tif", red, t10),
        "B08": _write(tmp_path / "B08.tif", nir, t10),
        "SCL": _write(tmp_path / "SCL.tif", scl20, Affine(20, 0, X0, 0, -20, Y0)),
        "tmp": tmp_path,
    }


def test_read_field_window_exact_alignment(synthetic_scene: dict) -> None:
    geom = _utm_rect_as_lonlat(X0 + 32, Y0 - 152, X0 + 128, Y0 - 88)
    fw = read_field_window({k: synthetic_scene[k] for k in ("B04", "B08", "SCL")}, geom)
    assert fw is not None and fw.alignment == "exact"
    # window snapped outward to the 20 m grid: SCL cols 1..6, rows 4..7 -> 10 m cols 2..13, rows 8..15
    assert fw.transform.c == X0 + 20 and fw.transform.f == Y0 - 80
    assert fw.red.shape == (8, 12)
    np.testing.assert_array_equal(fw.red, synthetic_scene["red"][8:16, 2:14])
    np.testing.assert_array_equal(fw.nir, synthetic_scene["nir"][8:16, 2:14])
    expected_scl = np.repeat(np.repeat(synthetic_scene["scl20"][4:8, 1:7], 2, axis=0), 2, axis=1)
    np.testing.assert_array_equal(fw.scl, expected_scl)
    # pixel centres x = 35..125 m (10 columns) and y = 95..145 m below the origin (6 rows) are inside
    assert int(fw.field_mask.sum()) == 10 * 6
    assert fw.field_mask[1:7, 1:11].all()


def test_read_field_window_misaligned_grid_uses_nearest(synthetic_scene: dict) -> None:
    tmp = synthetic_scene["tmp"]
    shifted = _write(tmp / "SCL_shift.tif", synthetic_scene["scl20"], Affine(20, 0, X0 + 3, 0, -20, Y0 - 3))
    geom = _utm_rect_as_lonlat(X0 + 32, Y0 - 152, X0 + 128, Y0 - 88)
    fw = read_field_window({"B04": synthetic_scene["B04"], "B08": synthetic_scene["B08"], "SCL": shifted}, geom)
    assert fw is not None and fw.alignment == "resampled"
    h, w = fw.red.shape
    for r in range(h):
        for c in range(w):
            x = fw.transform.c + 10 * (c + 0.5)
            y = fw.transform.f - 10 * (r + 0.5)
            sc, sr = int((x - (X0 + 3)) // 20), int(((Y0 - 3) - y) // 20)
            assert fw.scl[r, c] == synthetic_scene["scl20"][sr, sc]


def test_save_field_clips_reproduce_the_full_scene_window(synthetic_scene: dict, tmp_path: Path) -> None:
    item = {"id": "synthetic", "assets": {b: {"href": synthetic_scene[b]} for b in ("B04", "B08", "SCL")}}
    geom = _utm_rect_as_lonlat(X0 + 32, Y0 - 152, X0 + 128, Y0 - 88)
    clips = eob.save_field_clips(item, geom, tmp_path / "clips", "t", pad_m=20, resolve=lambda h: h)
    full = read_field_window({k: synthetic_scene[k] for k in ("B04", "B08", "SCL")}, geom)
    clipped = read_field_window(clips, geom)
    assert full is not None and clipped is not None and clipped.alignment == "exact"
    assert clipped.transform == full.transform
    for name in ("red", "nir", "scl", "field_mask"):
        np.testing.assert_array_equal(getattr(clipped, name), getattr(full, name))
    with rasterio.open(clips["SCL"]) as scl_src, rasterio.open(clips["B04"]) as red_src:
        assert scl_src.res == (20.0, 20.0) and red_src.res == (10.0, 10.0)
        assert scl_src.transform.c == red_src.transform.c and scl_src.transform.f == red_src.transform.f


def test_read_field_window_outside_returns_none(synthetic_scene: dict) -> None:
    far = _utm_rect_as_lonlat(X0 + 5000, Y0 - 5000, X0 + 5100, Y0 - 4900)
    assert read_field_window({k: synthetic_scene[k] for k in ("B04", "B08", "SCL")}, far) is None


def test_gdal_network_meter_parses_vsicurl_ranges() -> None:
    lg = logging.getLogger("rasterio._env")
    before = (logging.getLogger("rasterio").level, logging.getLogger("rasterio").propagate)
    with eob._GdalNetworkMeter() as meter:
        lg.debug("CPLE_None in VSICURL: Downloading 0-16383 (https://x.blob.core.windows.net/a.tif?sig=s)...")
        lg.debug("VSICURL: Downloading 100-199, 300-399 (https://x/a.tif)...")
        lg.debug("VSICURL: Got response_code=206")
    assert (meter.requests, meter.bytes) == (2, 16384 + 200)
    assert (logging.getLogger("rasterio").level, logging.getLogger("rasterio").propagate) == before


def test_redact_removes_sas_tokens() -> None:
    msg = "HTTP 403 for https://acc.blob.core.windows.net/c/B04.tif?st=1&se=2&sig=SECRET: denied"
    assert "SECRET" not in eob._redact(msg) and "B04.tif" in eob._redact(msg)


# ==================================================================================================
# StacEOBackend end to end, offline (real fixtures)
# ==================================================================================================
def _real_fixture_available() -> bool:
    return ITEM_FIXTURE.exists() and all(p.exists() for p in CLIP_FIXTURES.values())


@pytest.mark.skipif(not _real_fixture_available(), reason="real EO fixtures not generated yet")
def test_stac_backend_end_to_end_with_real_fixture(tmp_path: Path) -> None:
    item = json.loads(ITEM_FIXTURE.read_text(encoding="utf-8"))
    west = copy.deepcopy(item)
    west["id"], west["geometry"] = "relative-orbit-108", WEST
    west["properties"]["sat:relative_orbit"] = 108
    older = copy.deepcopy(item)
    older["id"] = "older-baseline-duplicate"
    older["properties"]["s2:processing_baseline"] = "04.00"
    page = _page([older, item, west])
    stac = NostradamusStac(BASE, cache_dir=tmp_path / "stac", offline=False,
                           transport=httpx.MockTransport(lambda r: httpx.Response(200, json=page)))
    local = {item["assets"][b]["href"]: str(p) for b, p in CLIP_FIXTURES.items()}
    backend = StacEOBackend(stac, sign=local.__getitem__, cache_dir=tmp_path / "eo", max_workers=1, offline=False)
    day = item_datetime(item).date()

    df = backend.ndvi_timeseries(FIELD.geometry, day, day, max_cloud=60)
    assert isinstance(backend, EOBackend)
    assert list(df.columns) == COLUMNS and df.index.name == "date" and len(df) == 1
    row = df.iloc[0]
    assert df.index[0] == pd.Timestamp(day)
    assert row["item_id"] == item["id"]
    run = df.attrs["eo_run"]
    assert (run["n_items_found"], run["n_footprint_covering"], run["n_acquisitions"], run["n_read"]) == (3, 2, 1, 1)
    # 7.5 ha at 10 m -> ~750 pixel centres inside the polygon
    assert abs(row["n_pixels"] - FIELD.area_ha * 100) <= 0.05 * FIELD.area_ha * 100
    assert 0.0 <= row["valid_fraction"] <= 1.0
    if row["valid_fraction"] >= backend.min_valid_fraction:
        assert -1.0 <= row["ndvi_p10"] <= row["ndvi_median"] <= row["ndvi_p90"] <= 1.0
    assert row["boa_offset"] == boa_add_offset(item)[0]
    assert df.attrs["source"]["nostradamus_component"] == "Data Cube"

    # Second call is served from the per-scene cache: the resolver must not be used any more.
    def boom(href: str) -> str:
        raise AssertionError("cache miss")

    cached = StacEOBackend(stac, sign=boom, cache_dir=tmp_path / "eo", offline=False).ndvi_timeseries(
        FIELD.geometry, day, day, 60)
    assert cached.attrs["eo_run"]["n_from_cache"] == 1
    pd.testing.assert_frame_equal(cached, df)

    # The clips were cut from a scene of the live 2020-2024 run: reading them offline must reproduce the
    # committed CSV row exactly (same pixels, same code path; CSV values are rounded to 4 decimals).
    if NDVI_FIXTURE.exists():
        ref = read_ndvi_csv(NDVI_FIXTURE).loc[pd.Timestamp(day)]
        assert ref["item_id"] == item["id"]
        assert int(ref["n_pixels"]) == int(row["n_pixels"]) and int(ref["n_valid"]) == int(row["n_valid"])
        assert ref["scl_counts"] == row["scl_counts"]
        for col in ("ndvi_mean", "ndvi_p10", "ndvi_p90", "ndvi_median", "valid_fraction"):
            assert (math.isnan(ref[col]) and math.isnan(row[col])) or ref[col] == pytest.approx(row[col], abs=6e-5)


@pytest.mark.skipif(not _real_fixture_available(), reason="real EO fixtures not generated yet")
def test_real_fixture_scl_mask_and_offset_effect() -> None:
    """The committed clip (2024-06-24, PB 05.10) is partly cloudy: SCL 8 pixels must be excluded."""
    item = json.loads(ITEM_FIXTURE.read_text(encoding="utf-8"))
    fw = read_field_window({b: str(p) for b, p in CLIP_FIXTURES.items()}, FIELD.geometry)
    assert fw is not None and fw.alignment == "exact"
    offset, basis = boa_add_offset(item)
    assert (offset, basis) == (-1000, "processing_baseline")
    stats = scene_ndvi_stats(fw.red, fw.nir, fw.scl, fw.field_mask, boa_offset=offset)
    assert stats["n_nodata"] == 0  # the field lies inside the relative-orbit-65 swath
    cloudy = sum(n for c, n in stats["scl_counts"].items() if c not in (4, 5))
    assert cloudy > 0 and stats["n_masked_scl"] == cloudy
    assert stats["n_valid"] == stats["n_pixels"] - stats["n_masked_scl"] - stats["n_nonpositive"]
    ignoring_offset = scene_ndvi_stats(fw.red, fw.nir, fw.scl, fw.field_mask, boa_offset=0)
    assert ignoring_offset["ndvi_mean"] < stats["ndvi_mean"]  # the offset matters for the time series


@pytest.mark.skipif(not _real_fixture_available(), reason="real EO fixtures not generated yet")
def test_command_line_ndvi_and_fixture_offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The CLI that produced the committed fixtures, run against the fixtures instead of the network."""
    item = json.loads(ITEM_FIXTURE.read_text(encoding="utf-8"))
    page = _page([item])
    real_client = NostradamusStac

    def mock_client(url: str) -> NostradamusStac:
        assert url == config.NOSTRADAMUS_DC_STAC["germany"]
        return real_client(url, transport=httpx.MockTransport(lambda r: httpx.Response(200, json=page)),
                           cache_dir=tmp_path / "stac", offline=False)

    local = {item["assets"][b]["href"]: str(p) for b, p in CLIP_FIXTURES.items()}
    monkeypatch.setattr(eob, "NostradamusStac", mock_client)
    monkeypatch.setattr(eob, "_pc_sign", local.__getitem__)
    monkeypatch.setattr(eob.config, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(eob.config, "OFFLINE", False)
    monkeypatch.setenv("AGRODUET_OFFLINE", "0")
    day = item_datetime(item).date().isoformat()

    out = tmp_path / "eo_ndvi_cli.csv"
    assert eob.main(["ndvi", "--field", "dlg-ww-01", "--start", day, "--end", day, "--max-cloud", "60",
                     "--out", str(out)]) == 0
    df = read_ndvi_csv(out)
    meta = json.loads(out.with_suffix(".meta.json").read_text(encoding="utf-8"))
    assert len(df) == 1 and df.iloc[0]["item_id"] == item["id"]
    assert meta["field_id"] == "dlg-ww-01" and meta["run"]["n_read"] == 1 and meta["run"]["n_failed"] == 0

    fx = tmp_path / "fx"
    assert eob.main(["fixture", "--field", "dlg-ww-01", "--date", day, "--out-dir", str(fx), "--pad-m", "20"]) == 0
    assert json.loads((fx / "eo_stac_item_s2_l2a.json").read_text(encoding="utf-8"))["id"] == item["id"]
    info = json.loads((fx / "eo_s2_clip.meta.json").read_text(encoding="utf-8"))
    assert set(info["clips"]) == {"B04", "B08", "SCL"} and all("\\" not in p for p in info["clips"].values())


def test_stac_backend_offline_without_cache_returns_empty_frame(tmp_path: Path) -> None:
    stac = NostradamusStac(BASE, transport=_failing_transport(), cache_dir=tmp_path / "stac", offline=True)
    backend = StacEOBackend(stac, cache_dir=tmp_path / "eo", offline=True, sign=lambda h: h)
    df = backend.ndvi_timeseries(FIELD.geometry, date(2023, 12, 1), date(2024, 1, 31), max_cloud=40)
    assert df.empty and list(df.columns) == COLUMNS and isinstance(df.index, pd.DatetimeIndex)
    assert df.attrs["eo_run"]["missing_chunks"] == ["2023-12-01/2023-12-31", "2024-01-01/2024-01-31"]
    strict = StacEOBackend(NostradamusStac(BASE, transport=httpx.MockTransport(lambda r: httpx.Response(404)),
                                           cache_dir=tmp_path / "stac2", offline=False),
                           strict=True, sign=lambda h: h, offline=False)
    with pytest.raises(EODataUnavailable):
        strict.ndvi_timeseries(FIELD.geometry, date(2024, 1, 1), date(2024, 1, 31))


def test_stac_backend_isolates_failing_scenes(tmp_path: Path) -> None:
    feats = [_item("broken")]
    feats[0]["assets"] = {b: {"href": f"https://example.invalid/{b}.tif"} for b in ("B04", "B08", "SCL")}
    stac = NostradamusStac(BASE, cache_dir=tmp_path / "stac", offline=False,
                           transport=httpx.MockTransport(lambda r: httpx.Response(200, json=_page(feats))))

    def missing_file(href: str) -> str:
        return str(tmp_path / "does-not-exist.tif")

    backend = StacEOBackend(stac, sign=missing_file, cache_dir=tmp_path / "eo", offline=False, retry_delay_s=0)
    df = backend.ndvi_timeseries(FIELD.geometry, date(2024, 5, 15), date(2024, 5, 15))
    assert df.empty
    assert df.attrs["eo_run"]["n_failed"] == 1 and df.attrs["eo_run"]["failures"][0]["item_id"] == "broken"
    assert not (tmp_path / "eo").exists() or not list((tmp_path / "eo").rglob("*.json")), "failures are not cached"


def test_assemble_picks_best_scene_per_date_and_masks_low_valid_fraction(tmp_path: Path) -> None:
    def rec(iid: str, when: str, n_valid: int, frac: float, ndvi: float, cloud: float = 1.0) -> dict:
        return {"status": "ok", "item_id": iid, "datetime": when, "cloud_cover": cloud, "processing_baseline": "05.10",
                "boa_offset": -1000, "mgrs_tile": "32UPC", "relative_orbit": 65, "platform": "Sentinel-2A",
                "n_pixels": 100, "n_valid": n_valid, "valid_fraction": frac, "ndvi_mean": ndvi, "ndvi_p10": ndvi,
                "ndvi_p90": ndvi, "ndvi_median": ndvi, "ndvi_std": 0.0, "scl_counts": {4: n_valid, 9: 100 - n_valid}}

    df = eob._assemble([rec("a", "2024-05-15T10:00:00Z", 40, 0.4, 0.7), rec("b", "2024-05-15T10:00:05Z", 90, 0.9, 0.8),
                        rec("c", "2024-05-20T10:00:00Z", 10, 0.1, 0.5),
                        {"status": "no_coverage", "item_id": "d", "datetime": "2024-05-25T10:00:00Z"}], 0.5)
    assert list(df.index.strftime("%Y-%m-%d")) == ["2024-05-15", "2024-05-20"]
    assert df.loc["2024-05-15", "item_id"] == "b" and df.loc["2024-05-15", "ndvi_mean"] == pytest.approx(0.8)
    assert math.isnan(df.loc["2024-05-20", "ndvi_mean"])
    assert df.loc["2024-05-20", "valid_fraction"] == pytest.approx(0.1)
    assert df.loc["2024-05-15", "scl_counts"] == "4:90;9:10"

    path = write_ndvi_csv(df, tmp_path / "eo_ndvi_test.csv", meta={"k": 1})
    back = read_ndvi_csv(path)
    assert back.index.name == "date" and isinstance(back.index, pd.DatetimeIndex)
    assert back.loc["2024-05-15", "processing_baseline"] == "05.10"
    assert back.loc["2024-05-15", "ndvi_mean"] == pytest.approx(0.8)
    assert json.loads((tmp_path / "eo_ndvi_test.meta.json").read_text()) == {"k": 1}


def test_year_chunks() -> None:
    assert eob._year_chunks(date(2020, 3, 1), date(2022, 2, 1)) == [
        (date(2020, 3, 1), date(2020, 12, 31)), (date(2021, 1, 1), date(2021, 12, 31)),
        (date(2022, 1, 1), date(2022, 2, 1))]
    assert eob._year_chunks(date(2024, 5, 1), date(2024, 5, 31)) == [(date(2024, 5, 1), date(2024, 5, 31))]


def test_lazy_reexports_and_protocol() -> None:
    from agroduet.data.stac_eo import DatacubeEOBackend as D2, StacEOBackend as S2, export_cog as E2

    assert S2 is StacEOBackend and D2 is DatacubeEOBackend and E2 is export_cog
    assert isinstance(StacEOBackend(stac=object(), sign=str), EOBackend)
    with pytest.raises(AttributeError):
        getattr(stac_eo, "does_not_exist")


# ==================================================================================================
# The committed live time series (produced by `python -m agroduet.data.eo_backends ndvi ...`)
# ==================================================================================================
@pytest.mark.skipif(not NDVI_FIXTURE.exists(), reason="live NDVI fixture not generated yet")
def test_committed_ndvi_fixture_is_consistent() -> None:
    df = read_ndvi_csv(NDVI_FIXTURE)
    meta = json.loads(NDVI_FIXTURE.with_suffix(".meta.json").read_text(encoding="utf-8"))
    assert isinstance(df.index, pd.DatetimeIndex) and df.index.name == "date"
    assert df.index.is_monotonic_increasing and df.index.is_unique
    assert list(df.columns[:4]) == NDVI_COLUMNS
    assert df.index.min() >= pd.Timestamp(meta["start"]) and df.index.max() <= pd.Timestamp(meta["end"])
    assert df["valid_fraction"].between(0, 1).all()
    valid = df["ndvi_mean"].notna()
    # NDVI statistics exist exactly when enough of the field was clear
    assert (valid == (df["valid_fraction"] >= meta["min_valid_fraction"])).all()
    sub = df[valid]
    assert sub["ndvi_mean"].between(-1, 1).all()
    # (the mean may fall below p10 with a heavy lower tail; the median may not)
    assert (sub["ndvi_p10"] <= sub["ndvi_median"] + 1e-4).all() and (sub["ndvi_median"] <= sub["ndvi_p90"] + 1e-4).all()
    assert (df["cloud_cover"] <= meta["max_cloud"]).all()
    assert ((df["processing_baseline"] >= "04.00") == (df["boa_offset"] == -1000)).all()
    assert (df["n_valid"] <= df["n_pixels"]).all()
    assert meta["run"]["n_rows"] == len(df) and meta["run"]["n_valid_scenes"] == int(valid.sum())
    assert meta["algo_version"] == ALGO_VERSION
    assert meta["source"]["nostradamus_component"] == "Data Cube"


# ==================================================================================================
# Datacube backend (control flow against a fake datacube; real CiaB test in Sprint 1)
# ==================================================================================================
class _FakeDataset:
    def __init__(self, ds_id: str, props: dict, red: int, nir: int, scl: int) -> None:
        self.id = ds_id
        self.metadata_doc = {"properties": props}
        self.center_time = None
        self.values = (red, nir, scl)


class _FakeDatacube:
    """Mimics ``Datacube.find_datasets`` / ``Datacube.load`` (one dataset per load, 10 m UTM grid)."""

    def __init__(self, datasets: list[_FakeDataset], accepts_patch_url: bool = True) -> None:
        self.datasets = datasets
        self.accepts_patch_url = accepts_patch_url
        self.find_query: dict = {}
        self.load_calls: list[dict] = []

    def find_datasets(self, **query: object) -> list[_FakeDataset]:
        self.find_query = query
        return list(self.datasets)

    def load(self, **kwargs: object) -> xr.Dataset:
        if "patch_url" in kwargs and not self.accepts_patch_url:
            raise TypeError("load() got an unexpected keyword argument 'patch_url'")
        self.load_calls.append(kwargs)
        (ds,) = kwargs["datasets"]  # type: ignore[misc]
        to_utm = Transformer.from_crs("EPSG:4326", kwargs["output_crs"], always_xy=True)
        (x0, x1), (y0, y1) = kwargs["x"], kwargs["y"]  # type: ignore[misc]
        xs_, ys_ = to_utm.transform([x0, x1, x0, x1], [y0, y0, y1, y1])
        res = kwargs["resolution"][1]  # type: ignore[index]
        gx0, gx1 = math.floor(min(xs_) / res) * res, math.ceil(max(xs_) / res) * res
        gy0, gy1 = math.floor(min(ys_) / res) * res, math.ceil(max(ys_) / res) * res
        xs = np.arange(gx0 + res / 2, gx1, res)
        ys = np.arange(gy1 - res / 2, gy0, -res)
        red, nir, scl = ds.values
        shape_ = (1, ys.size, xs.size)
        return xr.Dataset(
            {"B04": (("time", "y", "x"), np.full(shape_, red, "uint16")),
             "B08": (("time", "y", "x"), np.full(shape_, nir, "uint16")),
             "SCL": (("time", "y", "x"), np.full(shape_, scl, "uint8"))},
            coords={"time": [np.datetime64("2024-01-01")], "y": ys, "x": xs})


def _ds_props(when: str, baseline: str, cloud: float) -> dict:
    return {"datetime": when, "s2:processing_baseline": baseline, "eo:cloud_cover": cloud, "s2:mgrs_tile": "32UPC",
            "sat:relative_orbit": 65, "platform": "Sentinel-2A"}


@pytest.mark.parametrize("accepts_patch_url", [True, False])
def test_datacube_backend_with_fake_datacube(accepts_patch_url: bool) -> None:
    fake = _FakeDatacube([
        _FakeDataset("new", _ds_props("2024-05-15T10:15:59Z", "05.10", 1.0), 2500, 5000, 4),
        _FakeDataset("old-dup", _ds_props("2024-05-15T10:15:59Z", "04.00", 1.0), 1, 1, 4),
        _FakeDataset("pre2022", _ds_props("2021-06-01T10:20:00Z", "03.00", 5.0), 2500, 5000, 5),
        _FakeDataset("cloudy-scene", _ds_props("2023-07-01T10:20:00Z", "05.10", 85.0), 2500, 5000, 4),
        _FakeDataset("cloudy-field", _ds_props("2023-07-06T10:20:00Z", "05.10", 30.0), 2500, 5000, 9),
    ], accepts_patch_url=accepts_patch_url)
    backend = DatacubeEOBackend(fake, patch_url=lambda u: u)
    assert isinstance(backend, EOBackend)
    df = backend.ndvi_timeseries(FIELD.geometry, date(2021, 1, 1), date(2024, 12, 31), max_cloud=60)

    assert fake.find_query["product"] == "s2_l2a" and fake.find_query["crs"] == "EPSG:4326"
    assert fake.find_query["time"] == ("2021-01-01", "2024-12-31")
    assert all(c["output_crs"] == "EPSG:32632" and c["resolution"] == (-10.0, 10.0) for c in fake.load_calls)
    assert all(c["measurements"] == ["B04", "B08", "SCL"] for c in fake.load_calls)
    assert all(("patch_url" in c) == accepts_patch_url for c in fake.load_calls)
    assert len(fake.load_calls) == 3  # duplicate dropped, cloudy scene filtered before loading
    assert list(df.index.strftime("%Y-%m-%d")) == ["2021-06-01", "2023-07-06", "2024-05-15"]
    assert df.loc["2024-05-15", "ndvi_mean"] == pytest.approx(0.25 / 0.55)   # PB 05.10: offset -1000
    assert df.loc["2021-06-01", "ndvi_mean"] == pytest.approx(2500 / 7500)   # PB 03.00: no offset
    assert math.isnan(df.loc["2023-07-06", "ndvi_mean"]) and df.loc["2023-07-06", "valid_fraction"] == 0
    assert df.loc["2024-05-15", "item_id"] == "new"
    assert abs(df.loc["2024-05-15", "n_pixels"] - 750) <= 40


@pytest.mark.skipif(importlib.util.find_spec("datacube") is not None, reason="datacube installed")
def test_datacube_backend_requires_datacube() -> None:
    with pytest.raises(EODataUnavailable, match="Cube-in-a-Box"):
        DatacubeEOBackend()


# ==================================================================================================
# COG export
# ==================================================================================================
def test_export_cog_roundtrip_2d(tmp_path: Path) -> None:
    xs = X0 + 5 + 10 * np.arange(6)
    ys = Y0 - 5 - 10 * np.arange(4)
    data = np.arange(24, dtype="float32").reshape(4, 6) / 10
    da = xr.DataArray(data, dims=("y", "x"), coords={"y": ys, "x": xs},
                      attrs={"crs": "EPSG:32632", "nodata": -9999.0, "long_name": "ndvi"})
    path = export_cog(da, tmp_path / "out" / "ndvi.tif")
    with rasterio.open(path) as src:
        assert src.tags(ns="IMAGE_STRUCTURE").get("LAYOUT") == "COG"
        assert src.crs.to_epsg() == 32632
        assert src.transform == Affine(10, 0, X0, 0, -10, Y0)
        assert src.nodata == -9999.0 and src.tags()["long_name"] == "ndvi"
        np.testing.assert_array_equal(src.read(1), data)


def test_export_cog_3d_with_odc_geobox(tmp_path: Path) -> None:
    from odc.geo.geobox import GeoBox
    from odc.geo.xr import xr_zeros

    gbox = GeoBox((8, 10), Affine(10, 0, X0, 0, -10, Y0), "EPSG:32632")
    base = xr_zeros(gbox, dtype="uint16")
    stack = xr.concat([base + 1, base + 2], dim="band").assign_coords(band=["red", "nir"])
    path = export_cog(stack, tmp_path / "stack.tif", nodata=0)
    with rasterio.open(path) as src:
        assert src.count == 2 and src.descriptions == ("red", "nir")
        assert src.transform == Affine(10, 0, X0, 0, -10, Y0) and src.crs.to_epsg() == 32632
        assert int(src.read(2).max()) == 2


def test_export_cog_requires_crs(tmp_path: Path) -> None:
    da = xr.DataArray(np.zeros((2, 2), "uint8"), dims=("y", "x"), coords={"y": [1.5, 0.5], "x": [0.5, 1.5]})
    with pytest.raises(ValueError, match="CRS"):
        export_cog(da, tmp_path / "x.tif")


# ==================================================================================================
# Live NOSTRADAMUS STAC (network)
# ==================================================================================================
@pytest.mark.network
def test_live_nostradamus_stac_discovers_s2_items_for_dlg_in_may_2024(tmp_path: Path) -> None:
    bbox = shape(FIELD.geometry).bounds
    with NostradamusStac(config.NOSTRADAMUS_DC_STAC["germany"], cache_dir=tmp_path) as stac:
        assert "s2_l2a" in {c["id"] for c in stac.collections()}
        items = stac.search("s2_l2a", bbox, date(2024, 5, 1), date(2024, 5, 31), limit=100)
        paged = stac.search("s2_l2a", bbox, date(2024, 5, 1), date(2024, 5, 31), limit=5)
        assert stac.last_search["pages"] >= 2 or len(paged) <= 5
    assert items, "the Germany Data Cube should index Sentinel-2 L2A scenes over the DLG site in May 2024"
    assert {i["id"] for i in items} == {i["id"] for i in paged}
    for it in items:
        when = item_datetime(it)
        assert (when.year, when.month) == (2024, 5)
        assert it["properties"]["odc:product"] == "s2_l2a"
        for band in ("B04", "B08", "SCL"):
            assert ".blob.core.windows.net/" in it["assets"][band]["href"]
    covering = dedupe_acquisitions(filter_items_covering(items, FIELD.geometry))
    assert covering and all(item_summary(i)["has_ndvi_bands"] for i in covering)


@pytest.mark.network
@pytest.mark.slow
def test_live_single_scene_ndvi_for_demo_field(tmp_path: Path) -> None:
    stac = NostradamusStac(config.NOSTRADAMUS_DC_STAC["germany"], cache_dir=tmp_path / "stac")
    backend = StacEOBackend(stac, cache_dir=tmp_path / "eo", strict=True)
    df = backend.ndvi_timeseries(FIELD.geometry, date(2024, 5, 15), date(2024, 5, 15), max_cloud=100)
    assert len(df) == 1
    row = df.iloc[0]
    assert abs(row["n_pixels"] - FIELD.area_ha * 100) <= 0.05 * FIELD.area_ha * 100
    assert 0 <= row["valid_fraction"] <= 1 and row["boa_offset"] == -1000


@pytest.mark.network
@pytest.mark.slow
def test_live_boa_offset_between_processing_baselines(tmp_path: Path) -> None:
    """The same acquisition (2021-12-22, R065, T32UPC) is indexed with PB 03.00 and PB 04.00."""
    import planetary_computer

    stac = NostradamusStac(config.NOSTRADAMUS_DC_STAC["germany"], cache_dir=tmp_path)
    items = filter_items_covering(stac.search("s2_l2a", FIELD.geometry, date(2021, 12, 22), date(2021, 12, 22)),
                                  FIELD.geometry)
    by_pb = {i["properties"].get("s2:processing_baseline"): i for i in items}
    if not {"03.00", "04.00"} <= set(by_pb):
        pytest.skip(f"baseline pair not (or no longer) indexed: {sorted(by_pb)}")
    mtd = {pb: httpx.get(planetary_computer.sign(by_pb[pb]["assets"]["product-metadata"]["href"]), timeout=60).text
           for pb in ("03.00", "04.00")}
    assert parse_boa_add_offsets(mtd["03.00"]) == {}
    offsets = parse_boa_add_offsets(mtd["04.00"])
    assert offsets["B04"] == offsets["B08"] == -1000
    windows = {}
    for pb in ("03.00", "04.00"):
        hrefs = {b: planetary_computer.sign(by_pb[pb]["assets"][b]["href"]) for b in ("B04", "B08", "SCL")}
        with rasterio.Env(**GDAL_ENV):
            windows[pb] = read_field_window(hrefs, FIELD.geometry)
    for band in ("red", "nir"):
        a = getattr(windows["03.00"], band).astype("int64")
        b = getattr(windows["04.00"], band).astype("int64")
        both = (a > 0) & (b > 0)
        assert both.sum() > 100
        assert 800 <= float(np.median((b - a)[both])) <= 1300
