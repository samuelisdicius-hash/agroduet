# SPDX-License-Identifier: Apache-2.0
"""Discovery of Earth-observation scenes in the NOSTRADAMUS Data Cube Explorer STAC (Tier B).

The NOSTRADAMUS country Data Cubes publish their Open Data Cube index through a public
"ODC Explorer" STAC API (STAC 1.1.0). This module is a small, cache-first HTTP client for it plus
helpers for Sentinel-2 L2A item metadata (processing baseline, BOA offset, duplicate acquisitions,
footprint checks) and the provenance record shown to users.

Behaviour of the live Germany endpoint, verified on 2026-11-30 (and encoded in the tests):

* ``GET {base}/collections/{id}/items?bbox=&datetime=&limit=`` answers ``302`` with a redirect to
  ``{base}/search?collection={id}&...``; the redirect is followed transparently.
* Pagination uses ``links[rel="next"]`` with absolute ``http://`` URLs (``_o`` = offset); the server
  answers ``http://`` with ``301`` to ``https://``, so next links are rewritten to the scheme of
  ``base_url`` before they are requested. The server honoured ``limit`` up to at least 500.
* ``item["collection"]`` is the Planetary Computer collection (``"sentinel-2-l2a"``); the Data Cube
  product name is ``properties["odc:product"]`` (``"s2_l2a"``).
* Asset hrefs (B04, B08, SCL, ...) are Microsoft Planetary Computer Azure blobs; reading them needs a
  SAS token (``planetary_computer.sign``). Hrefs are kept unsigned in caches and fixtures.
* The spatial filter matches the dataset extent, so items whose real footprint does NOT cover a field
  are returned as well (for the DLG demo field: every relative-orbit-108 scene of tile 32UPC). Use
  :func:`filter_items_covering` before reading pixels.
* The same acquisition can be indexed twice with different processing baselines (original and ESA
  reprocessing, e.g. 04.00 and 05.10); :func:`dedupe_acquisitions` keeps the newest baseline.

All responses are cached on disk under ``config.CACHE_DIR / "stac"``; with ``AGRODUET_OFFLINE=1`` only
the cache is used.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit

import httpx
from shapely.geometry import box, shape

from .. import config
from ..models import DataSourceRef

log = logging.getLogger(__name__)

__all__ = [
    "BOA_OFFSET_CUTOFF",
    "NostradamusStac",
    "StacError",
    "StacOfflineError",
    "boa_add_offset",
    "country_key",
    "dedupe_acquisitions",
    "eo_source_ref",
    "filter_items_covering",
    "item_datetime",
    "item_summary",
    "processing_baseline",
    "stac_url_for",
    # re-exported lazily from eo_backends (see __getattr__ at the end of this module)
    "EOBackend",
    "StacEOBackend",
    "DatacubeEOBackend",
    "export_cog",
]

#: HTTP status codes that are retried with exponential back-off.
RETRY_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
#: Searches whose end date is older than this many days are treated as immutable (cached forever).
HISTORICAL_AFTER_DAYS = 30
#: First day of ESA processing baseline 04.00 (BOA_ADD_OFFSET introduced), ESA SentiWiki "S2 Products".
BOA_OFFSET_CUTOFF = date(2022, 1, 25)
#: BOA_ADD_OFFSET of Sentinel-2 L2A products with processing baseline >= 04.00 (all bands).
BOA_ADD_OFFSET_PB04 = -1000

_COUNTRY_ALIASES = {
    "de": "germany", "deu": "germany", "germany": "germany", "deutschland": "germany",
    "cy": "cyprus", "cyp": "cyprus", "cyprus": "cyprus",
    "ch": "switzerland", "che": "switzerland", "switzerland": "switzerland",
    "si": "slovenia", "svn": "slovenia", "slovenia": "slovenia",
    "rs": "serbia", "srb": "serbia", "serbia": "serbia",
}
_ENV_SUFFIX = {"germany": "DE", "cyprus": "CY", "switzerland": "CH", "slovenia": "SI", "serbia": "RS"}


class StacError(RuntimeError):
    """The STAC API could not be queried (network/HTTP error, invalid response)."""


class StacOfflineError(StacError):
    """Offline mode is active and the requested response is not in the on-disk cache."""


# --------------------------------------------------------------------------------------------------
# Endpoints and provenance
# --------------------------------------------------------------------------------------------------
def country_key(country: str) -> str:
    """Normalise a country code or name (``"DE"``, ``"germany"``, ``"CY"`` ...) to a Data Cube key.

    Raises:
        ValueError: if the country has no NOSTRADAMUS Data Cube.
    """
    key = _COUNTRY_ALIASES.get(str(country).strip().lower())
    if key is None:
        raise ValueError(f"no NOSTRADAMUS Data Cube known for country {country!r}")
    return key


def stac_url_for(country: str) -> str:
    """STAC base URL of a country Data Cube.

    Order of precedence: ``config.NOSTRADAMUS_DC_STAC`` (itself env-overridable), the environment
    variable ``NOSTRADAMUS_DC_STAC_<ISO2>``, then the documented host pattern
    ``https://<country>-dc.nostradamus-platform.eu/explorer/stac`` (same layout for all cubes).
    """
    key = country_key(country)
    if key in config.NOSTRADAMUS_DC_STAC:
        return config.NOSTRADAMUS_DC_STAC[key]
    env = os.getenv(f"NOSTRADAMUS_DC_STAC_{_ENV_SUFFIX[key]}")
    if env:
        return env
    return f"https://{key}-dc.nostradamus-platform.eu/explorer/stac"


def eo_source_ref(
    site_country: str,
    *,
    collection: str = "s2_l2a",
    retrieved_at: datetime | None = None,
    freshness_hours: float | None = None,
) -> DataSourceRef:
    """Provenance record for Sentinel-2 data discovered through a NOSTRADAMUS country Data Cube.

    Args:
        site_country: ISO code or name of the site country (``Site.country``, e.g. ``"DE"``).
        collection: Data Cube product / STAC collection id.
        retrieved_at: when the data were retrieved (UTC), if known.
        freshness_hours: age of the newest observation used, if known.
    """
    key = country_key(site_country)
    return DataSourceRef(
        id=f"nostradamus-{key}-dc-{collection}",
        name=f"Sentinel-2 L2A ({collection}) via NOSTRADAMUS {key.title()} Data Cube STAC",
        provider=(
            "NOSTRADAMUS Data Cube (Open Data Cube Explorer STAC); Copernicus Sentinel-2 (ESA); "
            "Cloud Optimized GeoTIFFs hosted by Microsoft Planetary Computer"
        ),
        url=stac_url_for(key),
        license="Contains modified Copernicus Sentinel data (2020-2024 archive of the NOSTRADAMUS Data Cube); "
                "Copernicus free, full and open data policy",
        retrieved_at=retrieved_at,
        freshness_hours=freshness_hours,
        nostradamus_component="Data Cube",
    )


# --------------------------------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------------------------------
def _as_date(value: date | datetime | str) -> date:
    """Coerce a date, datetime or ISO string to a :class:`datetime.date`."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _fmt_coord(value: float) -> str:
    """Stable, compact text for a coordinate (7 decimals ~ 1 cm) - also used in cache keys."""
    text = f"{float(value):.7f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _bbox(bbox: Sequence[float] | Mapping[str, Any]) -> tuple[float, float, float, float]:
    """Accept ``(minx, miny, maxx, maxy)`` or a GeoJSON geometry and return a lon/lat bbox."""
    if isinstance(bbox, Mapping):
        minx, miny, maxx, maxy = shape(bbox).bounds
    else:
        if len(bbox) != 4:
            raise ValueError("bbox must have 4 numbers: minx, miny, maxx, maxy")
        minx, miny, maxx, maxy = (float(v) for v in bbox)
    if not (minx <= maxx and miny <= maxy):
        raise ValueError(f"invalid bbox {bbox!r}")
    return minx, miny, maxx, maxy


def _canonical_url(url: str) -> str:
    """Canonical form of a URL for cache keys: sorted query, http/https treated as the same resource."""
    parts = urlsplit(url)
    query = urlencode(sorted(parse_qsl(parts.query, keep_blank_values=True)))
    scheme = "https" if parts.scheme in ("http", "https") else parts.scheme
    return urlunsplit((scheme, parts.netloc.lower(), parts.path.rstrip("/"), query, ""))


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", text).strip("_") or "stac"


def _retry_after(resp: httpx.Response) -> float | None:
    value = resp.headers.get("Retry-After")
    if not value:
        return None
    try:
        return min(30.0, max(0.0, float(value)))
    except ValueError:
        return None


# --------------------------------------------------------------------------------------------------
# STAC client
# --------------------------------------------------------------------------------------------------
class NostradamusStac:
    """Cache-first client for the NOSTRADAMUS Data Cube Explorer STAC API (STAC 1.1.0).

    Every GET response is stored as JSON under ``cache_dir/<host>/<sha256(canonical url)>.json``.
    Searches whose end date is older than :data:`HISTORICAL_AFTER_DAYS` are cached forever (the
    archive does not change); other responses are refreshed after ``recent_ttl_hours``. If a refresh
    fails, the stale cached copy is served (stale-if-error). In offline mode only the cache is used.
    The cache of one host is capped (``AGRODUET_STAC_CACHE_MAX_FILES``, default 10,000 files, and
    ``AGRODUET_STAC_CACHE_MAX_MB``, default 1,024 MB): after a write the least recently written files are
    deleted until both limits hold (fix 2026-11-30: the API's scene search could grow it without bound).

    Args:
        base_url: STAC root, default the Germany Data Cube (``config.NOSTRADAMUS_DC_STAC["germany"]``).
        timeout: per-request timeout in seconds.
        retries: retries after the first attempt for transport errors and HTTP 408/425/429/5xx.
        backoff_s: base of the exponential back-off (``backoff_s * 2**attempt``).
        cache_dir: cache root; default ``config.CACHE_DIR / "stac"``.
        offline: force offline/online; default follows ``AGRODUET_OFFLINE``.
        recent_ttl_hours: freshness of non-historical responses.
        transport: optional ``httpx`` transport (tests use ``httpx.MockTransport``).
    """

    def __init__(
        self,
        base_url: str = config.NOSTRADAMUS_DC_STAC["germany"],
        *,
        timeout: float = 60.0,
        retries: int = 3,
        backoff_s: float = 1.0,
        cache_dir: str | os.PathLike[str] | None = None,
        offline: bool | None = None,
        recent_ttl_hours: float = 24.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._base_parts = urlsplit(self.base_url)
        root = Path(cache_dir) if cache_dir is not None else Path(config.CACHE_DIR) / "stac"
        self.cache_dir = root / _slug(self._base_parts.netloc or "stac")
        self.retries = max(0, int(retries))
        self.backoff_s = max(0.0, float(backoff_s))
        self.recent_ttl_s = float(recent_ttl_hours) * 3600.0
        self._offline = offline
        headers = {"Accept": "application/geo+json, application/json;q=0.9"}
        user_agent = os.getenv("AGRODUET_HTTP_USER_AGENT")
        if user_agent:
            headers["User-Agent"] = user_agent
        self._client = httpx.Client(
            timeout=httpx.Timeout(timeout, connect=min(timeout, 20.0)),
            follow_redirects=True,
            headers=headers,
            transport=transport,
        )
        #: Counters for transparency/reporting: network requests, cache hits, bytes received, retries.
        self.stats: dict[str, int] = {"requests": 0, "cache_hits": 0, "stale_hits": 0, "bytes": 0, "retries": 0}
        #: Summary of the last :meth:`search` call (pages, items, numberMatched).
        self.last_search: dict[str, Any] = {}

    # -- context management -------------------------------------------------------------------------
    def close(self) -> None:
        """Close the underlying HTTP connection pool."""
        self._client.close()

    def __enter__(self) -> "NostradamusStac":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def offline(self) -> bool:
        """True when only the on-disk cache may be used (constructor flag or ``AGRODUET_OFFLINE=1``)."""
        if self._offline is not None:
            return self._offline
        return bool(config.OFFLINE) or os.getenv("AGRODUET_OFFLINE", "0") == "1"

    # -- public API ---------------------------------------------------------------------------------
    def collections(self) -> list[dict[str, Any]]:
        """All collections of the Data Cube (``GET /collections``, following ``next`` links)."""
        out: list[dict[str, Any]] = []
        url: str | None = f"{self.base_url}/collections"
        seen: set[str] = set()
        while url and _canonical_url(url) not in seen and len(seen) < 50:
            seen.add(_canonical_url(url))
            body = self._get_json(url, ttl_s=24 * 3600.0)
            out.extend(body.get("collections", []))
            url = self._next_href(body, url)
        return out

    def search(
        self,
        collection: str,
        bbox: Sequence[float] | Mapping[str, Any],
        start: date | datetime | str,
        end: date | datetime | str,
        limit: int = 100,
        *,
        max_items: int | None = None,
        max_pages: int = 500,
    ) -> list[dict[str, Any]]:
        """Items of one collection intersecting ``bbox`` with acquisition dates in ``[start, end]``.

        Uses ``/collections/{id}/items?bbox=&datetime=&limit=`` (the cross-collection ``/search``
        endpoint is not relied upon) and follows ``links[rel="next"]`` until exhausted.

        Args:
            collection: collection id, e.g. ``"s2_l2a"``.
            bbox: ``(minx, miny, maxx, maxy)`` in EPSG:4326 or a GeoJSON geometry.
            start, end: inclusive calendar-date range (UTC).
            limit: page size requested from the server.
            max_items: stop after this many items (``None`` = all).
            max_pages: safety cap on the number of pages.

        Returns:
            STAC Item dicts (unsigned asset hrefs), de-duplicated by id, in server order.
        """
        if not collection or "/" in collection:
            raise ValueError(f"invalid collection id {collection!r}")
        minx, miny, maxx, maxy = _bbox(bbox)
        d0, d1 = _as_date(start), _as_date(end)
        if d1 < d0:
            raise ValueError("end must not be before start")
        params: dict[str, Any] | None = {
            "bbox": ",".join(_fmt_coord(v) for v in (minx, miny, maxx, maxy)),
            "datetime": f"{d0:%Y-%m-%d}T00:00:00Z/{d1:%Y-%m-%d}T23:59:59Z",
            "limit": int(limit),
        }
        historical = d1 < datetime.now(timezone.utc).date() - timedelta(days=HISTORICAL_AFTER_DAYS)
        ttl_s = None if historical else self.recent_ttl_s

        url: str | None = f"{self.base_url}/collections/{quote(collection, safe='')}/items"
        items: list[dict[str, Any]] = []
        ids: set[str] = set()
        seen: set[str] = set()
        pages = 0
        matched: Any = None
        while url:
            full = str(httpx.URL(url, params=params)) if params else url
            key = _canonical_url(full)
            if key in seen:
                log.warning("STAC pagination loop detected at %s; stopping", full)
                break
            seen.add(key)
            body = self._get_json(url, params, ttl_s=ttl_s)
            pages += 1
            if matched is None:
                matched = body.get("numberMatched")
            for feature in body.get("features", []):
                fid = feature.get("id")
                if fid in ids:
                    continue
                ids.add(fid)
                items.append(feature)
                if max_items is not None and len(items) >= max_items:
                    self.last_search = {"pages": pages, "items": len(items), "matched": matched}
                    return items
            if pages >= max_pages:
                log.warning("STAC search stopped after max_pages=%d", max_pages)
                break
            url, params = self._next_href(body, full), None
        self.last_search = {"pages": pages, "items": len(items), "matched": matched}
        return items

    def scene_summaries(
        self,
        geometry: Mapping[str, Any],
        start: date | datetime | str,
        end: date | datetime | str,
        *,
        collection: str = "s2_l2a",
        max_cloud: float | None = None,
        dedupe: bool = True,
    ) -> list[dict[str, Any]]:
        """Compact summaries of the scenes that really cover ``geometry`` (for ``/api/v1/eo/scenes``).

        Items are filtered by footprint, optionally de-duplicated (newest processing baseline per
        acquisition) and filtered by scene cloud cover, and sorted by acquisition time.
        """
        items = self.search(collection, geometry, start, end)
        items = filter_items_covering(items, geometry)
        if dedupe:
            items = dedupe_acquisitions(items)
        if max_cloud is not None:
            items = [
                it for it in items
                if it.get("properties", {}).get("eo:cloud_cover") is None
                or float(it["properties"]["eo:cloud_cover"]) <= max_cloud
            ]
        items.sort(key=lambda it: it.get("properties", {}).get("datetime") or "")
        return [item_summary(it, base_url=self.base_url) for it in items]

    # -- internals ----------------------------------------------------------------------------------
    def _next_href(self, body: Mapping[str, Any], current_url: str) -> str | None:
        """Absolute URL of the ``next`` page (GET only), rewritten to the scheme of ``base_url``."""
        for link in body.get("links", []) or []:
            if link.get("rel") != "next" or not link.get("href"):
                continue
            if str(link.get("method", "GET")).upper() != "GET" or link.get("body"):
                log.warning("STAC next link requires %s with a body; not supported", link.get("method"))
                return None
            href = urljoin(current_url, link["href"])
            parts = urlsplit(href)
            if parts.netloc.lower() == self._base_parts.netloc.lower() and parts.scheme != self._base_parts.scheme:
                href = urlunsplit((self._base_parts.scheme, parts.netloc, parts.path, parts.query, parts.fragment))
            return href
        return None

    def _cache_path(self, url: str) -> Path:
        digest = hashlib.sha256(_canonical_url(url).encode("utf-8")).hexdigest()
        return self.cache_dir / f"{digest}.json"

    def _read_cache(self, path: Path) -> dict[str, Any] | None:
        try:
            with path.open("r", encoding="utf-8") as fh:
                entry = json.load(fh)
            if not isinstance(entry, dict) or "body" not in entry:
                raise ValueError("unexpected cache layout")
            return entry
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            log.warning("ignoring unreadable STAC cache entry %s (%s)", path, exc)
            return None

    def _write_cache(self, path: Path, url: str, body: Any) -> None:
        entry = {"url": url, "fetched_at": datetime.now(timezone.utc).isoformat(), "fetched_at_epoch": time.time(),
                 "body": body}
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(entry, fh, separators=(",", ":"))
            os.replace(tmp, path)
        except OSError as exc:  # a read-only cache must not break discovery
            log.warning("could not write STAC cache %s (%s)", path, exc)
            return
        self._enforce_cache_cap()

    def _enforce_cache_cap(self) -> int:
        """Delete the oldest cache files beyond the file-count / size caps; return the number deleted."""
        max_files = int(os.getenv("AGRODUET_STAC_CACHE_MAX_FILES", "10000") or 0)
        max_bytes = int(float(os.getenv("AGRODUET_STAC_CACHE_MAX_MB", "1024") or 0) * 1024 * 1024)
        try:
            entries = [(e.stat().st_mtime, e.stat().st_size, e.path) for e in os.scandir(self.cache_dir)
                       if e.is_file() and e.name.endswith(".json")]
        except OSError:
            return 0
        total = sum(size for _, size, _ in entries)
        deleted = 0
        for _, size, path in sorted(entries):
            if (max_files <= 0 or len(entries) - deleted <= max_files) and (max_bytes <= 0 or total <= max_bytes):
                break
            try:
                os.remove(path)
            except OSError:
                continue
            deleted += 1
            total -= size
        if deleted:
            log.info("STAC cache %s: %d old file(s) removed (cap)", self.cache_dir, deleted)
        return deleted

    def _get_json(self, url: str, params: Mapping[str, Any] | None = None, *, ttl_s: float | None = None) -> Any:
        """GET JSON through the on-disk cache (see class docstring for the policy)."""
        full = str(httpx.URL(url, params=dict(params))) if params else url
        path = self._cache_path(full)
        cached = self._read_cache(path)
        if cached is not None:
            age = time.time() - float(cached.get("fetched_at_epoch", 0.0))
            if self.offline or ttl_s is None or age <= ttl_s:
                self.stats["cache_hits"] += 1
                return cached["body"]
        if self.offline:
            raise StacOfflineError(f"offline mode and no cached response for {full}")
        try:
            body = self._fetch(full)
        except StacError as exc:
            if cached is not None:
                log.warning("STAC request failed (%s); serving stale cache for %s", exc, full)
                self.stats["stale_hits"] += 1
                return cached["body"]
            raise
        self._write_cache(path, full, body)
        return body

    def _fetch(self, url: str) -> Any:
        """GET with retries/back-off; returns parsed JSON or raises :class:`StacError`."""
        last_error: Exception | None = None
        delay = 0.0
        for attempt in range(self.retries + 1):
            if attempt:
                self.stats["retries"] += 1
                time.sleep(delay)
            try:
                resp = self._client.get(url)
            except httpx.TransportError as exc:  # connect/read timeouts, DNS, resets
                last_error = exc
                delay = self.backoff_s * (2 ** attempt)
                continue
            self.stats["requests"] += 1
            if resp.status_code in RETRY_STATUS:
                last_error = StacError(f"HTTP {resp.status_code} for {url}")
                delay = _retry_after(resp) or self.backoff_s * (2 ** attempt)
                continue
            if resp.status_code >= 400:
                raise StacError(f"HTTP {resp.status_code} for {url}: {resp.text[:200]!r}")
            self.stats["bytes"] += len(resp.content)
            try:
                return resp.json()
            except ValueError as exc:
                raise StacError(f"invalid JSON from {url}") from exc
        raise StacError(f"giving up after {self.retries + 1} attempts: {url} ({last_error})") from last_error


# --------------------------------------------------------------------------------------------------
# Sentinel-2 item metadata helpers
# --------------------------------------------------------------------------------------------------
def item_datetime(item: Mapping[str, Any]) -> datetime | None:
    """Acquisition time of a STAC item (timezone-aware UTC) or ``None``."""
    props = item.get("properties", {}) or {}
    value = props.get("datetime") or props.get("start_datetime")
    if not value:
        return None
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def processing_baseline(item: Mapping[str, Any]) -> tuple[int, int] | None:
    """ESA processing baseline ``(major, minor)`` from ``s2:processing_baseline`` or the product URI."""
    props = item.get("properties", {}) or {}
    value = props.get("s2:processing_baseline")
    if value not in (None, ""):
        match = re.fullmatch(r"\s*(\d{1,2})\.(\d{1,2})\s*", str(value))
        if match:
            return int(match.group(1)), int(match.group(2))
    for key in ("s2:product_uri", "s2:datatake_id", "s2:granule_id", "title"):
        match = re.search(r"_N(\d{2})(\d{2})(?:[_.]|$)", str(props.get(key) or ""))
        if match:
            return int(match.group(1)), int(match.group(2))
    return None


def boa_add_offset(item: Mapping[str, Any]) -> tuple[int, str]:
    """BOA_ADD_OFFSET to add to L2A digital numbers before dividing by 10000, and its basis.

    ESA (SentiWiki "S2 Products"): from processing baseline 04.00 (25 Jan 2022) the L2A dynamic range is
    shifted, ``SR = (DN + BOA_ADD_OFFSET) / QUANTIFICATION_VALUE``; DN=0 stays NO_DATA. The offset is
    -1000 for all bands (verified in the MTD_MSIL2A.xml of a NOSTRADAMUS-indexed PB 04.00 product).

    Returns:
        ``(offset, basis)`` where basis is ``"processing_baseline"``, ``"harmonized"`` (catalogue says the
        offset was already removed), or ``"acquisition_date_assumed"`` when no baseline is available.
    """
    props = item.get("properties", {}) or {}
    if props.get("earthsearch:boa_offset_applied") is True:
        return 0, "harmonized"
    baseline = processing_baseline(item)
    if baseline is not None:
        return (BOA_ADD_OFFSET_PB04 if baseline >= (4, 0) else 0), "processing_baseline"
    acquired = item_datetime(item)
    if acquired is not None and acquired.date() >= BOA_OFFSET_CUTOFF:
        return BOA_ADD_OFFSET_PB04, "acquisition_date_assumed"
    return 0, "acquisition_date_assumed"


def item_covers(item: Mapping[str, Any], geometry: Mapping[str, Any]) -> bool:
    """True if the item's footprint intersects the field geometry (both EPSG:4326 GeoJSON).

    Items without geometry fall back to their ``bbox``; items with neither are kept (unknown).
    """
    field = shape(geometry)
    if item.get("geometry"):
        footprint = shape(item["geometry"])
    elif item.get("bbox") and len(item["bbox"]) in (4, 6):
        b = [float(v) for v in item["bbox"]]
        footprint = box(b[0], b[1], b[3], b[4]) if len(b) == 6 else box(b[0], b[1], b[2], b[3])
    else:
        return True
    if not footprint.is_valid:
        footprint = footprint.buffer(0)
    return bool(footprint.intersects(field))


def filter_items_covering(items: Iterable[Mapping[str, Any]], geometry: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Keep only items whose footprint intersects ``geometry`` (see :func:`item_covers`)."""
    return [dict(it) for it in items if item_covers(it, geometry)]


def _acquisition_key(item: Mapping[str, Any]) -> tuple[Any, ...]:
    props = item.get("properties", {}) or {}
    acquired = item_datetime(item)
    stamp = acquired.replace(microsecond=0).isoformat() if acquired else item.get("id")
    return (props.get("s2:mgrs_tile"), props.get("sat:relative_orbit"), props.get("platform"), stamp)


def dedupe_acquisitions(items: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """One item per acquisition (tile, relative orbit, platform, time to the second).

    When the same acquisition is indexed several times (ESA reprocessing), the item with the newest
    processing baseline (then the newest ``s2:generation_time``) is kept. Order of first appearance is
    preserved.
    """
    best: dict[tuple[Any, ...], dict[str, Any]] = {}
    order: list[tuple[Any, ...]] = []

    def rank(it: Mapping[str, Any]) -> tuple[tuple[int, int], str]:
        props = it.get("properties", {}) or {}
        return processing_baseline(it) or (-1, -1), str(props.get("s2:generation_time") or "")

    for it in items:
        key = _acquisition_key(it)
        if key not in best:
            order.append(key)
            best[key] = dict(it)
        elif rank(it) > rank(best[key]):
            best[key] = dict(it)
    return [best[k] for k in order]


def item_summary(item: Mapping[str, Any], *, base_url: str | None = None) -> dict[str, Any]:
    """Compact, JSON-serialisable description of one scene (for the API and the PWA)."""
    props = item.get("properties", {}) or {}
    acquired = item_datetime(item)
    offset, basis = boa_add_offset(item)
    baseline = processing_baseline(item)
    links = {link.get("rel"): link.get("href") for link in item.get("links", []) or [] if link.get("href")}
    self_href = links.get("self")
    if self_href and base_url:
        base = urlsplit(base_url)
        parts = urlsplit(self_href)
        if parts.netloc.lower() == base.netloc.lower():
            self_href = urlunsplit((base.scheme, parts.netloc, parts.path, parts.query, parts.fragment))
    assets = item.get("assets", {}) or {}
    return {
        "id": item.get("id"),
        "datetime": acquired.isoformat().replace("+00:00", "Z") if acquired else None,
        "date": acquired.date().isoformat() if acquired else None,
        "collection": props.get("odc:product") or item.get("collection"),
        "title": props.get("title"),
        "platform": props.get("platform"),
        "mgrs_tile": props.get("s2:mgrs_tile"),
        "relative_orbit": props.get("sat:relative_orbit"),
        "cloud_cover": props.get("eo:cloud_cover"),
        "nodata_pixel_percentage": props.get("s2:nodata_pixel_percentage"),
        "processing_baseline": f"{baseline[0]:02d}.{baseline[1]:02d}" if baseline else None,
        "boa_add_offset": offset,
        "boa_offset_basis": basis,
        "crs": props.get("proj:code") or (f"EPSG:{props['proj:epsg']}" if props.get("proj:epsg") else None),
        "has_ndvi_bands": all(k in assets for k in ("B04", "B08", "SCL")),
        "stac_item_url": self_href,
        "canonical_url": links.get("canonical"),
    }


# --------------------------------------------------------------------------------------------------
# Lazy re-exports so that ``from agroduet.data.stac_eo import StacEOBackend`` also works
# --------------------------------------------------------------------------------------------------
_LAZY = {"EOBackend", "StacEOBackend", "DatacubeEOBackend", "export_cog"}


def __getattr__(name: str) -> Any:  # PEP 562
    if name in _LAZY:
        from . import eo_backends

        return getattr(eo_backends, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
