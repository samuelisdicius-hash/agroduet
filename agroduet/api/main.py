# SPDX-License-Identifier: Apache-2.0
"""AgroDuet REST API (Tier B, cloud): FastAPI with OpenAPI v3 at ``/docs`` and ``/openapi.json``.

Run (from ``prototype/``)::

    ./.venv/Scripts/python.exe -m uvicorn agroduet.api.main:app --port 8000

Endpoints (``/api/v1``, see docs/CONTRACT.md): health, sites, fields (GeoJSON), field risk card,
field time series, edge events (idempotent on ``event_id``), edge alerts, scouting observations
(idempotent on ``client_id``), data-source provenance, NOSTRADAMUS Data Cube scene discovery, plus
``/api/v1/i18n/{lang}`` (the engine's EN/DE/LT/EL label catalogue for the PWA). The PWA is served as
static files from ``prototype/pwa`` at ``/`` when that folder exists.

Configuration (environment variables, no secrets in code):

* ``AGRODUET_DB_PATH`` - SQLite file (default ``config.CACHE_DIR / "agroduet.db"``);
* ``AGRODUET_PWA_DIR`` - static PWA folder (default ``prototype/pwa``); only the app shell is served
  (``index.html``, ``styles.css``, ``manifest.webmanifest``, ``sw.js`` and ``src/``, ``i18n/``, ``icons/``,
  ``vendor/``, ``mock/``), never tests, tools or the development server;
* ``AGRODUET_EDGE_TOKEN`` - bearer token required by ``POST /api/v1/edge/*`` and ``GET /api/v1/observations``
  (``Authorization: Bearer <token>``). Without a token these endpoints are CLOSED (HTTP 403) unless
  ``AGRODUET_EDGE_AUTH=off`` explicitly opens them for local lab use;
* ``AGRODUET_RATE_LIMIT_PER_MIN`` - requests per minute and client for ``POST /api/v1/observations`` and
  ``GET /api/v1/eo/scenes`` (default 60; 0 = off; in-memory, per process);
* ``AGRODUET_API_DOCS`` - ``off`` disables the Swagger UI at ``/docs`` (``/openapi.json`` stays);
* ``AGRODUET_CORS_ORIGINS`` - extra comma-separated CORS origins (localhost is always allowed). CORS applies to
  the REST API (``/api/...``) only: the PWA's static files carry no CORS headers and no ``Vary: Origin``, which
  made the service worker miss its cached app shell offline (fix of defect D1, 2026-11-30);
* ``AGRODUET_EDGE_DEVICE_CROPS`` - ``device=crop`` pairs for the cloud re-evaluation of edge alerts
  (default: crop of the nearest demo field to the device coordinates, see :func:`edge_device_crop`);
* ``AGRODUET_RISKCARD_EO=1`` - allow risk cards to read new Sentinel-2 scenes live through the Data Cube
  (slow first run); by default only B3's on-disk NDVI cache or committed fixture is used (no network);
* ``AGRODUET_M4_TEMPLATE`` / ``AGRODUET_M1_TEMPLATE`` - path or URL templates of NOSTRADAMUS M4 disease-risk
  and M1 CDI rasters (e.g. ``/data/m4/{disease}_{yyyymmdd}.tif``); when present they override the
  AgroDuet rule scores / indicator drought class (see :mod:`agroduet.engine.fusion`).

Request bodies may be gzip-compressed (``Content-Encoding: gzip``), which saves bandwidth for edge
nodes on weak links; decompression is size-limited. Every request body (compressed or not) is limited to
16 MB by :class:`RequestBodyMiddleware`, independent of the FastAPI version. Responses carry basic security
headers (``X-Content-Type-Options``, ``Referrer-Policy``, ``X-Frame-Options`` / CSP ``frame-ancestors``).

Static app-shell files are sent gzip-compressed to clients that accept it (text types only) and with
``Cache-Control`` (:func:`static_cache_control`): ``no-cache`` - revalidation with the ``ETag`` on every use -
for ``index.html``, ``sw.js``, the manifest and the other unversioned app files, so a new service worker
and app version are picked up at once; one day for ``vendor/`` and ``icons/`` (fix of defect D7, 2026-11-30).
Error responses (401, 403, 404, 413, 422, 429, 503 and 400 for a broken gzip body) are declared in
``/openapi.json`` with the bodies they really have; every HTTP 422 uses FastAPI's validation-error body
(``{"detail": [{"loc", "msg", "type"}, ...]}``), also for the checks made inside an endpoint (fix of D2).
"""
from __future__ import annotations

import contextlib
import gzip
import hmac
import importlib
import logging
import math
import os
import threading
import time
import zlib
from collections import OrderedDict
from collections.abc import Awaitable, Callable, MutableMapping, Sequence
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any

import anyio
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response

from .. import __version__, config
from ..engine import explain, fusion, timeseries
from ..models import TS_MAX_YEAR, TS_MIN_YEAR, DataSourceRef, EdgeAlert, EdgeEvent, FieldParcel, Observation, RiskCard, Site
from .store import Store

log = logging.getLogger(__name__)

__all__ = ["API_PREFIX", "app", "create_app", "default_db_path", "default_pwa_dir"]

API_PREFIX = "/api/v1"
MAX_EVENTS_PER_REQUEST = 10_000
MAX_BODY_BYTES = 16 * 1024 * 1024
MAX_GUNZIP_BYTES = 32 * 1024 * 1024
LIVE_CARD_TTL_S = 15 * 60.0
REPLAY_CARD_TTL_S = 6 * 3600.0
TIMESERIES_TTL_S = 3600.0
EO_TTL_S = 3600.0
EO_MAX_RANGE_DAYS = 3 * 366
CLOUD_RULES_LOOKBACK = timedelta(hours=48)   # fallback path only (no stateful RuleEngine available)
EDGE_FIELD_MATCH_M = 2000.0                    # heuristic: max. distance device -> demo field for the crop
_LOCAL_ORIGINS = r"^https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$"
# Static files of the PWA that the API serves (allow-list; tests, tools and dev_server.py stay private)
PWA_ALLOWED_FILES = frozenset({"index.html", "styles.css", "manifest.webmanifest", "sw.js"})
PWA_ALLOWED_DIRS = frozenset({"src", "i18n", "icons", "vendor", "mock"})
# Static-file delivery (D7). Text files of the app shell are gzip-compressed for clients that accept it; mock/
# (demo data that the service worker re-wraps with copied headers) and binary images are sent as they are.
STATIC_GZIP_SUFFIXES = frozenset({".html", ".js", ".css", ".json", ".webmanifest", ".svg"})
STATIC_GZIP_EXCLUDED_DIRS = frozenset({"mock"})
STATIC_GZIP_LEVEL = 6
# Unversioned app files must be revalidated (ETag) on every use, so that a deployed update - above all a new
# sw.js - is seen at once; vendor/ (Leaflet 1.9.4) and icons/ change only with a release: one day.
STATIC_LONG_CACHE_DIRS = frozenset({"vendor", "icons"})
STATIC_CACHE_NO_CACHE = "no-cache"
STATIC_CACHE_LONG = "public, max-age=86400"
SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"strict-origin-when-cross-origin"),
    (b"x-frame-options", b"DENY"),
)
FRAME_ANCESTORS_CSP = b"frame-ancestors 'none'"
# Swagger UI for /docs: pinned version with Subresource Integrity (hashes of the files served by
# cdn.jsdelivr.net, computed 2026-11-30); FastAPI's default loads the floating major version "@5".
SWAGGER_UI_VERSION = "5.17.14"
SWAGGER_JS = (f"https://cdn.jsdelivr.net/npm/swagger-ui-dist@{SWAGGER_UI_VERSION}/swagger-ui-bundle.js",
              "sha384-wmyclcVGX/WhUkdkATwhaK1X1JtiNrr2EoYJ+diV3vj4v6OC5yCeSu+yW13SYJep")
SWAGGER_CSS = (f"https://cdn.jsdelivr.net/npm/swagger-ui-dist@{SWAGGER_UI_VERSION}/swagger-ui.css",
               "sha384-wxLW6kwyHktdDGr6Pv1zgm/VGJh99lfUbzSn6HNHBENZlCN7W602k9VkGdxuFvPn")
RATE_WINDOW_S = 60.0


# ================================================================================================
# Helpers
# ================================================================================================
def default_db_path() -> Path:
    """SQLite location: ``AGRODUET_DB_PATH`` or ``config.CACHE_DIR / "agroduet.db"``."""
    env = os.getenv("AGRODUET_DB_PATH")
    return Path(env) if env else Path(config.CACHE_DIR) / "agroduet.db"


def default_pwa_dir() -> Path:
    """Static PWA folder: ``AGRODUET_PWA_DIR`` or ``prototype/pwa``."""
    env = os.getenv("AGRODUET_PWA_DIR")
    return Path(env) if env else Path(config.ROOT_DIR) / "pwa"


class TTLCache:
    """Small thread-safe LRU cache with per-entry time-to-live (risk cards, time series, EO scenes)."""

    def __init__(self, maxsize: int = 256) -> None:
        self.maxsize = maxsize
        self._data: OrderedDict[Any, tuple[float, Any]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: Any) -> Any | None:
        with self._lock:
            item = self._data.get(key)
            if item is None:
                return None
            expires, value = item
            if expires < time.monotonic():
                del self._data[key]
                return None
            self._data.move_to_end(key)
            return value

    def set(self, key: Any, value: Any, ttl_s: float) -> None:
        with self._lock:
            self._data[key] = (time.monotonic() + ttl_s, value)
            self._data.move_to_end(key)
            while len(self._data) > self.maxsize:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


class RequestBodyMiddleware:
    """Pure-ASGI middleware: limits EVERY request body to :data:`MAX_BODY_BYTES` (HTTP 413) and inflates
    ``Content-Encoding: gzip`` bodies (decompressed size limited to ``max_bytes``).

    The limit does not depend on the FastAPI version (``FastAPI(max_body_size=...)`` is ignored by older
    releases, fix 2026-11-30). Bodies are read completely before the application sees them, which is
    fine for the small JSON bodies of this API. FastAPI's own limit is not set: in releases that honour it,
    it sits outside this middleware and answers ``text/plain``, not the JSON error body that
    ``/openapi.json`` declares for HTTP 413 (D2 follow-up, 2026-11-30).
    """

    def __init__(self, app: Callable[..., Awaitable[None]], max_bytes: int = MAX_GUNZIP_BYTES) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: MutableMapping[str, Any], receive: Callable[[], Awaitable[dict]],
                       send: Callable[[dict], Awaitable[None]]) -> None:
        if scope.get("type") != "http" or scope.get("method") in ("GET", "HEAD", "OPTIONS"):
            await self.app(scope, receive, send)
            return
        headers = scope.get("headers") or []
        encoding = b""
        declared = None
        for k, v in headers:
            if k.lower() == b"content-encoding":
                encoding = v.lower().strip()
            elif k.lower() == b"content-length":
                try:
                    declared = int(v)
                except ValueError:
                    declared = None
        if declared is not None and declared > MAX_BODY_BYTES:
            await JSONResponse({"detail": "request body too large"}, status_code=413)(scope, receive, send)
            return
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body.extend(message.get("body", b""))
            if len(body) > MAX_BODY_BYTES:
                await JSONResponse({"detail": "request body too large"}, status_code=413)(scope, receive, send)
                return
            if not message.get("more_body", False):
                break
        if encoding not in (b"gzip", b"x-gzip"):
            await self.app(scope, _replay(bytes(body), receive), send)
            return
        try:
            inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
            data = inflater.decompress(bytes(body), self.max_bytes + 1)
            if len(data) > self.max_bytes or inflater.unconsumed_tail:
                raise ValueError("decompressed body too large")
            if not inflater.eof:
                raise ValueError("truncated gzip stream")
        except (zlib.error, ValueError) as exc:
            await JSONResponse({"detail": f"invalid gzip request body: {exc}"}, status_code=400)(scope, receive, send)
            return
        new_headers = [(k, v) for k, v in headers if k.lower() not in (b"content-encoding", b"content-length")]
        new_headers.append((b"content-length", str(len(data)).encode("ascii")))
        inner_scope = dict(scope)
        inner_scope["headers"] = new_headers
        await self.app(inner_scope, _replay(data, receive), send)


GzipRequestMiddleware = RequestBodyMiddleware   # former name (v0.1.0)


def _replay(data: bytes, receive: Callable[[], Awaitable[dict]]) -> Callable[[], Awaitable[dict]]:
    """ASGI ``receive`` that delivers an already read body once, then defers to the server."""
    delivered = False

    async def replay_receive() -> dict:
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": data, "more_body": False}
        return await receive()

    return replay_receive


class SecurityHeadersMiddleware:
    """Pure-ASGI middleware adding basic security headers to every HTTP response (H9 of the review):
    ``X-Content-Type-Options: nosniff``, ``Referrer-Policy``, ``X-Frame-Options: DENY`` and, when the
    response sets no CSP of its own, ``Content-Security-Policy: frame-ancestors 'none'`` (a ``<meta>``
    CSP, as in the PWA's index.html, cannot set ``frame-ancestors``)."""

    def __init__(self, app: Callable[..., Awaitable[None]]) -> None:
        self.app = app

    async def __call__(self, scope: MutableMapping[str, Any], receive: Callable[[], Awaitable[dict]],
                       send: Callable[[dict], Awaitable[None]]) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: dict) -> None:
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers") or [])
                present = {k.lower() for k, _ in headers}
                headers += [(k, v) for k, v in SECURITY_HEADERS if k not in present]
                if b"content-security-policy" not in present:
                    headers.append((b"content-security-policy", FRAME_ANCESTORS_CSP))
                message = dict(message, headers=headers)
            await send(message)

        await self.app(scope, receive, send_with_headers)


def static_cache_control(parts: Sequence[str]) -> str:
    """``Cache-Control`` of a static PWA file (path segments below the PWA folder; ``[]`` = ``index.html``).

    ``no-cache`` (store, but revalidate with the ``ETag`` before every use; an unchanged file costs a 304)
    for ``index.html``, ``sw.js``, ``manifest.webmanifest`` and every other unversioned app file, so the
    browser checks the service worker on every update check and never mixes old and new modules;
    ``public, max-age=86400`` for ``vendor/`` and ``icons/``, which change only with a release (their URLs
    carry no version, hence one day and not longer). The service worker's precache bypasses the HTTP cache
    (``cache: 'reload'``), so these values never delay an app update.
    """
    if len(parts) > 1 and parts[0] in STATIC_LONG_CACHE_DIRS:
        return STATIC_CACHE_LONG
    return STATIC_CACHE_NO_CACHE


def _accepts_gzip(accept_encoding: str) -> bool:
    """True if an ``Accept-Encoding`` header value allows gzip (``gzip`` or ``*`` with ``q`` > 0)."""
    allowed: dict[str, bool] = {}
    for part in accept_encoding.split(","):
        coding, _, params = part.strip().partition(";")
        q = 1.0
        for param in params.split(";"):
            key, _, value = param.strip().partition("=")
            if key.strip().lower() == "q":
                try:
                    q = float(value)
                except ValueError:
                    q = 0.0
        allowed[coding.strip().lower()] = q > 0
    return allowed.get("gzip", allowed.get("x-gzip", allowed.get("*", False)))


def _weak_etag(etag: str) -> str:
    return etag if etag.startswith("W/") else f"W/{etag}"


class PwaStaticFiles(StaticFiles):
    """Static files restricted to the PWA app shell (:data:`PWA_ALLOWED_FILES`, :data:`PWA_ALLOWED_DIRS`),
    with ``Cache-Control`` (:func:`static_cache_control`) and gzip for text files (fix of D7).

    A compressed answer carries ``Content-Encoding: gzip``, ``Vary: Accept-Encoding`` and a weak ``ETag``
    (``W/"..."``: same file, different bytes on the wire; conditional requests with it still get a 304).
    Range requests and clients without gzip get the file unchanged (HEAD answers like GET, without body).
    Compressed bytes are kept in a small in-memory cache keyed by file and ``ETag`` (modification time and
    size).
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._gzip_cache: OrderedDict[tuple[str, str], bytes] = OrderedDict()
        self._gzip_lock = threading.Lock()

    async def get_response(self, path: str, scope: MutableMapping[str, Any]) -> Response:
        parts = [p for p in path.replace("\\", "/").split("/") if p not in ("", ".")]
        allowed = (not parts or (len(parts) == 1 and parts[0] in PWA_ALLOWED_FILES)
                   or (len(parts) > 1 and parts[0] in PWA_ALLOWED_DIRS))
        if not allowed:
            raise StarletteHTTPException(status_code=404)
        response = await super().get_response(path, scope)
        if response.status_code not in (200, 304):
            return response
        response.headers["cache-control"] = static_cache_control(parts)
        name = parts[-1] if parts else "index.html"
        compressible = (Path(name).suffix.lower() in STATIC_GZIP_SUFFIXES
                        and not (parts and parts[0] in STATIC_GZIP_EXCLUDED_DIRS))
        if not compressible:
            return response
        response.headers["vary"] = "Accept-Encoding"
        request_headers = Headers(scope=scope)
        if not _accepts_gzip(request_headers.get("accept-encoding", "")):
            return response
        if response.status_code == 304:
            if "etag" in response.headers:      # the client revalidates its compressed copy
                response.headers["etag"] = _weak_etag(response.headers["etag"])
            return response
        if "range" in request_headers or not isinstance(response, FileResponse):
            return response
        body = await anyio.to_thread.run_sync(self._gzipped, str(response.path), response.headers.get("etag", ""))
        headers = {k: v for k, v in response.headers.items() if k not in ("content-length", "accept-ranges", "etag")}
        headers["content-encoding"] = "gzip"
        if "etag" in response.headers:
            headers["etag"] = _weak_etag(response.headers["etag"])
        return Response(content=body, status_code=200, headers=headers)

    def _gzipped(self, full_path: str, etag: str) -> bytes:
        key = (full_path, etag)
        with self._gzip_lock:
            if key in self._gzip_cache:
                self._gzip_cache.move_to_end(key)
                return self._gzip_cache[key]
        data = gzip.compress(Path(full_path).read_bytes(), compresslevel=STATIC_GZIP_LEVEL, mtime=0)
        with self._gzip_lock:
            self._gzip_cache[key] = data
            while len(self._gzip_cache) > 128:
                self._gzip_cache.popitem(last=False)
        return data


class ApiCORSMiddleware:
    """CORS for the REST API only (paths below ``/api/``). Starlette's ``CORSMiddleware`` adds
    ``Vary: Origin`` to every response it wraps; on the PWA's static files that header made the service
    worker miss its precached modules offline, because Chrome sends ``Origin`` with module-script requests
    but not with the precache requests (defect D1). Static files are therefore passed by unchanged."""

    def __init__(self, app: Callable[..., Awaitable[None]], prefix: str = "/api/", **cors: Any) -> None:
        self.app = app
        self.prefix = prefix
        self.cors = CORSMiddleware(app, **cors)

    async def __call__(self, scope: MutableMapping[str, Any], receive: Callable[[], Awaitable[dict]],
                       send: Callable[[dict], Awaitable[None]]) -> None:
        if scope.get("type") == "http" and str(scope.get("path", "")).startswith(self.prefix):
            await self.cors(scope, receive, send)
        else:
            await self.app(scope, receive, send)


class RateLimiter:
    """Small in-memory sliding-window rate limit per (client, bucket); ``limit <= 0`` disables it."""

    def __init__(self, limit_per_window: int, window_s: float = RATE_WINDOW_S) -> None:
        self.limit = int(limit_per_window)
        self.window_s = window_s
        self._hits: dict[tuple[str, str], list[float]] = {}
        self._lock = threading.Lock()

    def check(self, client: str, bucket: str) -> float | None:
        """Register a request; return None if allowed, else the seconds until the next free slot."""
        if self.limit <= 0:
            return None
        now = time.monotonic()
        with self._lock:
            hits = [t for t in self._hits.get((client, bucket), []) if now - t < self.window_s]
            if len(hits) >= self.limit:
                self._hits[(client, bucket)] = hits
                return max(0.0, self.window_s - (now - hits[0]))
            hits.append(now)
            self._hits[(client, bucket)] = hits
            if len(self._hits) > 10_000:   # forget idle clients
                for key in [k for k, v in self._hits.items() if not v or now - v[-1] >= self.window_s]:
                    del self._hits[key]
            return None


def _safe_for_json(value: Any, depth: int = 0) -> Any:
    """Make a validation-error payload JSON-safe and small: non-finite floats as text, long strings and
    collections truncated (the input of a rejected request is echoed back in the 422 body)."""
    if depth > 6:
        return "..."
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, str):
        return value if len(value) <= 200 else value[:200] + "..."
    if isinstance(value, dict):
        return {str(k): _safe_for_json(v, depth + 1) for k, v in list(value.items())[:50]}
    if isinstance(value, (list, tuple)):
        return [_safe_for_json(v, depth + 1) for v in list(value)[:50]]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)


async def _validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """HTTP 422 like FastAPI's default, but never fails on NaN/inf input and never echoes megabytes."""
    return JSONResponse(status_code=422, content={"detail": jsonable_encoder(_safe_for_json(list(exc.errors())))})


def _unprocessable(loc: Sequence[str | int], msg: str, value: Any = None) -> RequestValidationError:
    """HTTP 422 for a check made inside an endpoint, with the body that ``/openapi.json`` declares for every
    422 (``HTTPValidationError``: ``{"detail": [{"loc": [...], "msg": "...", "type": "value_error"}]}``).

    Fix of defect D2 (2026-11-30): these errors used to answer ``{"detail": "<string>"}``, which did not
    match the declared schema; the message text is unchanged.
    """
    error: dict[str, Any] = {"loc": list(loc), "msg": msg, "type": "value_error"}
    if value is not None:
        error["input"] = value
    return RequestValidationError([error])


def _rate_limited(bucket: str) -> Callable[[Request], None]:
    def dependency(request: Request) -> None:
        client = request.client.host if request.client is not None else "unknown"
        wait = request.app.state.rate_limiter.check(client, bucket)
        if wait is not None:
            raise HTTPException(status_code=429, detail="too many requests; try again later",
                                headers={"Retry-After": str(max(1, int(math.ceil(wait))))})
    return dependency


class EdgeIngestResult(BaseModel):
    """Answer of the idempotent edge upload endpoints."""

    accepted: int
    duplicates: int


class ObservationResult(BaseModel):
    """Answer of ``POST /api/v1/observations``."""

    stored: bool
    duplicate: bool


class HealthResult(BaseModel):
    status: str
    version: str


class ErrorDetail(BaseModel):
    """Error body with a text message (``{"detail": "..."}``): auth, rate-limit and size checks, unknown
    field (404), unavailable input data (503)."""

    detail: str


class EoUnavailable(BaseModel):
    """Reason why the NOSTRADAMUS Data Cube could not be queried."""

    error: str          # "offline" or "upstream_unavailable" (or "eo_unavailable": no STAC client)
    message: str


class EoErrorDetail(BaseModel):
    """Error body of ``GET /api/v1/eo/scenes`` when no scene list can be returned (HTTP 503)."""

    detail: EoUnavailable


AUTH_RESPONSES: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorDetail, "description": "Missing or invalid bearer token (AGRODUET_EDGE_TOKEN)"},
    403: {"model": ErrorDetail, "description": "No AGRODUET_EDGE_TOKEN configured: endpoint closed (lab opt-out "
                                                "AGRODUET_EDGE_AUTH=off)"},
}
BODY_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorDetail, "description": "Body declared as gzip (Content-Encoding) but not valid gzip"},
    413: {"model": ErrorDetail, "description": "Request body larger than 16 MB (or too many items)"},
}
RATE_RESPONSES: dict[int | str, dict[str, Any]] = {
    429: {"model": ErrorDetail, "description": "Too many requests from this client (AGRODUET_RATE_LIMIT_PER_MIN)"},
}
# Declared since the fix of D2 (2026-11-30); before, the 404 and 503 answers were missing from /openapi.json.
FIELD_RESPONSES: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorDetail, "description": "Unknown field_id"},
}
DATA_RESPONSES: dict[int | str, dict[str, Any]] = {
    503: {"model": ErrorDetail, "description": "Input data (e.g. the weather history) could not be loaded"},
}
EO_RESPONSES: dict[int | str, dict[str, Any]] = {
    503: {"model": EoErrorDetail, "description": "NOSTRADAMUS Data Cube STAC not reachable, or offline without a "
                                                 "cached answer"},
}


def _store(request: Request) -> Store:
    state = request.app.state
    with state.store_lock:
        if state.store is None:
            state.store = Store(state.db_path)
        return state.store


def _require_edge_token(request: Request) -> None:
    """Bearer-token check for edge uploads and the observation listing (``AGRODUET_EDGE_TOKEN``).

    Fails CLOSED: without a configured token the protected endpoints answer HTTP 403, unless
    ``AGRODUET_EDGE_AUTH=off`` explicitly opens them (local lab use only). Fix 2026-11-30 after a
    security review (the endpoints used to be open whenever no token was set).
    """
    expected = os.getenv("AGRODUET_EDGE_TOKEN", "")
    if not expected:
        if os.getenv("AGRODUET_EDGE_AUTH", "").strip().lower() == "off":
            return
        raise HTTPException(status_code=403, detail="endpoint disabled: set AGRODUET_EDGE_TOKEN (clients send "
                                                    "'Authorization: Bearer <token>') or AGRODUET_EDGE_AUTH=off "
                                                    "for local lab use")
    auth = request.headers.get("authorization", "")
    token = auth[7:] if auth.lower().startswith("bearer ") else ""
    if not hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="missing or invalid bearer token",
                            headers={"WWW-Authenticate": "Bearer"})


def _field_or_404(field_id: str) -> FieldParcel:
    field = config.FIELDS.get(field_id)
    if field is None:
        raise HTTPException(status_code=404, detail=f"unknown field {field_id!r}")
    return field


def _cache(request: Request) -> TTLCache:
    return request.app.state.cache


def make_stac_client(country: str) -> Any:
    """NOSTRADAMUS Data Cube STAC client of B3 for a site country (tests replace this factory)."""
    stac_eo = importlib.import_module("agroduet.data.stac_eo")
    return stac_eo.NostradamusStac(stac_eo.stac_url_for(country))


def _scene_summaries(client: Any, geometry: dict, start: date, end: date, collection: str,
                     max_cloud: float | None) -> list[dict[str, Any]]:
    if hasattr(client, "scene_summaries"):
        return list(client.scene_summaries(geometry, start, end, collection=collection, max_cloud=max_cloud))
    stac_eo = importlib.import_module("agroduet.data.stac_eo")
    items = client.search(collection, geometry, start, end)
    return [stac_eo.item_summary(it) for it in items]


def _utc(ts: datetime) -> datetime:
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _parse_device_crops(text: str) -> dict[str, str]:
    """``"dev-a=winter_wheat, dev-b=winter_barley"`` (``,`` or ``;`` separated) -> mapping."""
    out: dict[str, str] = {}
    for part in text.replace(";", ",").split(","):
        if "=" in part:
            dev, crop = (x.strip() for x in part.split("=", 1))
            if dev and crop:
                out[dev] = crop
    return out


def edge_device_crop(device_id: str, events: list[EdgeEvent]) -> str | None:
    """Crop whose infection rules apply to an edge device in the cloud re-evaluation.

    1. ``AGRODUET_EDGE_DEVICE_CROPS`` (``device=crop`` pairs) - explicit registration;
    2. otherwise the crop of the demo field nearest to the device coordinates carried by its events
       (point in polygon, else nearest centroid within :data:`EDGE_FIELD_MATCH_M`; heuristic - a station
       may serve several fields, register it explicitly in that case);
    3. otherwise ``None`` = the rules of all crops (the edge node itself is configured with its crop).
    """
    mapping = _parse_device_crops(os.getenv("AGRODUET_EDGE_DEVICE_CROPS", ""))
    if device_id in mapping:
        return mapping[device_id]
    coords = [(e.lat, e.lon) for e in events if e.lat is not None and e.lon is not None]
    if not coords:
        return None
    lat = sorted(c[0] for c in coords)[len(coords) // 2]
    lon = sorted(c[1] for c in coords)[len(coords) // 2]
    try:
        from shapely.geometry import Point, shape

        for f in config.FIELDS.values():
            if shape(f.geometry).contains(Point(lon, lat)):
                return f.crop
    except Exception as exc:  # noqa: BLE001 - fall back to the centroid distance
        log.debug("point-in-polygon test failed: %s", exc)
    best: tuple[float, str] | None = None
    for f in config.FIELDS.values():
        flat, flon = fusion.field_centroid(f)
        dy = (flat - lat) * 111_195.0
        dx = (flon - lon) * 111_195.0 * math.cos(math.radians(lat))
        dist = math.hypot(dx, dy)
        if best is None or dist < best[0]:
            best = (dist, f.crop)
    return best[1] if best is not None and best[0] <= EDGE_FIELD_MATCH_M else None


CLOUD_RULES_CHUNK = 5_000   # stored events fed to the cloud rule engine per transaction


def _evaluate_cloud_alerts(store: Store, events: list[EdgeEvent], lock: threading.Lock | None = None) -> int:
    """Re-run the edge alert rules (B4, :mod:`agroduet.edge.rules`) in the cloud for every device of an upload.

    Preferred path: a cloud copy of the device's stateful ``RuleEngine`` (same crop filter and rules
    as on the edge node, see :func:`edge_device_crop`) whose state is persisted in the store together
    with an evaluation watermark. On EVERY upload of a device - also one that contains only duplicates -
    all stored events above the watermark are fed to the engine in the order the edge node ingested
    them (``seq``; a reading that arrived late for an already closed slot is then skipped exactly as on
    the edge), and alerts, state and watermark are committed in one transaction. An evaluation that
    fails (or a crash after the events were stored) is therefore repeated on the next upload: the
    evaluation is at-least-once and, because alert ids are deterministic, never duplicates an alert.
    Fallback (no ``RuleEngine``): ``evaluate_events`` over the stored events from 48 h before the
    earliest event of the upload (an episode longer than that window may get a second id). Cloud-computed
    alerts get ``triggered_locally=False`` until the edge node reports the same id.
    """
    by_device: dict[str, list[EdgeEvent]] = {}
    for ev in events:
        by_device.setdefault(ev.device_id, []).append(ev)
    try:
        engine_cls = fusion._resolve("RuleEngine", "agroduet.edge.rules")
    except fusion.DependencyUnavailableError:
        engine_cls = None
    if engine_cls is not None and hasattr(engine_cls, "state_dict") and hasattr(engine_cls, "load_state"):
        new_alerts = 0
        with lock if lock is not None else contextlib.nullcontext():
            for device_id, evs in by_device.items():
                try:
                    new_alerts += _evaluate_device(store, engine_cls, device_id, edge_device_crop(device_id, evs))
                except Exception as exc:  # noqa: BLE001 - alerting must never reject an upload
                    # nothing was committed for the failed chunk: the next upload repeats it
                    log.warning("cloud alert evaluation failed for %s: %s", device_id, exc)
        return new_alerts
    try:
        evaluate = fusion._resolve("evaluate_events", "agroduet.edge.rules")
    except fusion.DependencyUnavailableError:
        return 0
    new_alerts = 0
    for device_id, evs in by_device.items():
        t0 = min(_utc(e.ts) for e in evs) - CLOUD_RULES_LOOKBACK
        t1 = max(_utc(e.ts) for e in evs)
        window = store.events(device_id, t0, t1)
        try:
            alerts = evaluate(window, device_id, crop=edge_device_crop(device_id, evs))
        except Exception as exc:  # noqa: BLE001 - alerting must never reject an upload
            log.warning("cloud alert evaluation failed for %s: %s", device_id, exc)
            continue
        cloud = [a.model_copy(update={"triggered_locally": False}) for a in alerts]
        new_alerts += store.add_alerts(cloud)[0]
    return new_alerts


def _evaluate_device(store: Store, engine_cls: Any, device_id: str, crop: str | None) -> int:
    """Feed the stored events of one device above its watermark to its cloud rule engine (see above)."""
    saved = store.rule_state(device_id)
    engine = engine_cls(device_id, crop=crop)
    watermark: int | None = None
    if saved is not None:
        if saved[0] == crop:
            engine.load_state(saved[1], saved[2])
        watermark = saved[3]
    new_alerts = 0
    while True:
        chunk = store.events_after(device_id, watermark, limit=CLOUD_RULES_CHUNK)
        if not chunk:
            return new_alerts
        alerts = []
        # seq = the edge node's ingest order (monotonic per device); rowid breaks ties
        for _rowid, ev in sorted(chunk, key=lambda item: (item[1].seq, item[0])):
            alerts += engine.update(ev)
        watermark = max(rowid for rowid, _ in chunk)
        cloud = [a.model_copy(update={"triggered_locally": False}) for a in alerts]
        new_alerts += store.commit_rule_evaluation(device_id, crop, engine.state_dict(), engine.slot_state(),
                                                   watermark, cloud)
        if len(chunk) < CLOUD_RULES_CHUNK:
            return new_alerts


# ================================================================================================
# Routes
# ================================================================================================
router = APIRouter(prefix=API_PREFIX)


@router.get("/health", response_model=HealthResult, tags=["meta"], summary="Liveness check")
def health() -> dict[str, str]:
    return {"status": "ok", "version": __version__}


@router.get("/sites", response_model=list[Site], tags=["fields"], summary="Demonstration sites")
def list_sites() -> list[Site]:
    return list(config.SITES.values())


@router.get("/fields", tags=["fields"], summary="Demo fields as a GeoJSON FeatureCollection",
            response_description="FeatureCollection; properties = FieldParcel without geometry")
def list_fields() -> dict[str, Any]:
    features = [
        {"type": "Feature", "id": f.id, "geometry": f.geometry,
         "properties": f.model_dump(mode="json", exclude={"geometry"})}
        for f in config.FIELDS.values()
    ]
    return {"type": "FeatureCollection", "features": features}


@router.get("/fields/{field_id}/riskcard", response_model=RiskCard, tags=["decision support"],
            responses={**FIELD_RESPONSES, **DATA_RESPONSES},
            summary="Field risk card (drought x disease x economics) with rendered explanations")
def get_riskcard(
    request: Request,
    field_id: str,
    on: Annotated[date | None, Query(alias="date", description="YYYY-MM-DD; default today. "
                                     "Past dates run in replay mode (observed weather as proxy forecast).")] = None,
    lang: Annotated[str, Query(max_length=16, description="en, de, lt or el (others fall back to en)")] = "en",
    price_eur_t: Annotated[float | None, Query(gt=0, le=10_000, description="Grain price override, EUR/t")] = None,
    treatment_cost_eur_ha: Annotated[float | None, Query(ge=0, le=10_000,
                                                         description="Fungicide + application cost, EUR/ha")] = None,
    efficacy: Annotated[float | None, Query(ge=0, le=1, description="Share of the loss a spray avoids")] = None,
) -> RiskCard:
    field = _field_or_404(field_id)
    now_day = fusion.today(field)          # the site's local date (weather contract), not the server's
    on = on or now_day
    if on > now_day:
        raise _unprocessable(("query", "date"), f"date {on} is in the future (today is {now_day} at the site)",
                             on.isoformat())
    code = explain.normalize_lang(lang)
    key = ("riskcard", field_id, on.isoformat(), code, price_eur_t, treatment_cost_eur_ha, efficacy)
    cache = _cache(request)
    cached = cache.get(key)
    if cached is not None:
        return cached
    try:
        card = fusion.build_risk_card(field, on, lang=code, price_eur_t=price_eur_t,
                                      treatment_cost_eur_ha=treatment_cost_eur_ha, efficacy=efficacy,
                                      today_override=now_day)
    except fusion.DataUnavailableError as exc:
        raise HTTPException(status_code=503, detail=f"data unavailable: {exc}") from exc
    except ValueError as exc:
        raise _unprocessable(("query",), str(exc)) from exc
    cache.set(key, card, REPLAY_CARD_TTL_S if on < now_day else LIVE_CARD_TTL_S)
    return card


@router.get("/fields/{field_id}/timeseries", tags=["decision support"],
            responses={**FIELD_RESPONSES, **DATA_RESPONSES},
            summary="Daily SPI-3, soil-moisture percentile, Zadoks stage and disease scores")
def get_timeseries(
    request: Request,
    field_id: str,
    start: Annotated[date | None, Query(description="YYYY-MM-DD; default end - 120 days")] = None,
    end: Annotated[date | None, Query(description="YYYY-MM-DD; default today")] = None,
) -> dict[str, Any]:
    field = _field_or_404(field_id)
    now_day = fusion.today(field)
    end = min(end or now_day, now_day)
    start = start or (end - timedelta(days=120))
    if start > end:
        raise _unprocessable(("query", "start"), "start must not be after end", start.isoformat())
    if (end - start).days > timeseries.MAX_RANGE_DAYS:
        raise _unprocessable(("query", "start"), f"range longer than {timeseries.MAX_RANGE_DAYS} days",
                             start.isoformat())
    key = ("timeseries", field_id, start.isoformat(), end.isoformat())
    cache = _cache(request)
    cached = cache.get(key)
    if cached is not None:
        return cached
    try:
        result = timeseries.field_timeseries(field, start, end)
    except fusion.DataUnavailableError as exc:
        raise HTTPException(status_code=503, detail=f"data unavailable: {exc}") from exc
    except ValueError as exc:
        raise _unprocessable(("query",), str(exc)) from exc
    cache.set(key, result, TIMESERIES_TTL_S)
    return result


@router.post("/edge/events", response_model=EdgeIngestResult, tags=["edge"],
             dependencies=[Depends(_require_edge_token)], responses={**AUTH_RESPONSES, **BODY_RESPONSES},
             summary="Upload edge sensor events (idempotent on event_id; at-least-once safe)")
def post_edge_events(request: Request, events: list[EdgeEvent]) -> EdgeIngestResult:
    if len(events) > MAX_EVENTS_PER_REQUEST:
        raise HTTPException(status_code=413, detail=f"at most {MAX_EVENTS_PER_REQUEST} events per request")
    store = _store(request)
    accepted, duplicates = store.add_events(events)
    if events and request.app.state.cloud_rules:
        # also on duplicate-only uploads: events stored earlier but not yet evaluated (failed or
        # interrupted evaluation) are picked up from the device's watermark
        _evaluate_cloud_alerts(store, events, request.app.state.rules_lock)
    return EdgeIngestResult(accepted=len(accepted), duplicates=duplicates)


@router.post("/edge/alerts", response_model=EdgeIngestResult, tags=["edge"],
             dependencies=[Depends(_require_edge_token)], responses={**AUTH_RESPONSES, **BODY_RESPONSES},
             summary="Upload alerts raised locally on an edge node (idempotent on alert_id)")
def post_edge_alerts(request: Request, alerts: list[EdgeAlert]) -> EdgeIngestResult:
    if len(alerts) > MAX_EVENTS_PER_REQUEST:
        raise HTTPException(status_code=413, detail=f"at most {MAX_EVENTS_PER_REQUEST} alerts per request")
    accepted, duplicates = _store(request).add_alerts(alerts)
    return EdgeIngestResult(accepted=accepted, duplicates=duplicates)


@router.get("/edge/alerts", response_model=list[EdgeAlert], tags=["edge"], summary="Edge alerts, newest first")
def get_edge_alerts(
    request: Request,
    device_id: Annotated[str | None, Query(max_length=128)] = None,
    since: Annotated[datetime | None, Query(description="ISO 8601 timestamp (UTC if naive)")] = None,
    limit: Annotated[int, Query(ge=1, le=5000)] = 200,
) -> list[EdgeAlert]:
    if since is not None and not TS_MIN_YEAR <= since.year <= TS_MAX_YEAR:
        raise _unprocessable(("query", "since"), f"since must be between {TS_MIN_YEAR} and {TS_MAX_YEAR}",
                             since.isoformat())
    return _store(request).alerts(device_id=device_id, since=since, limit=limit)


@router.post("/observations", response_model=ObservationResult, tags=["scouting"],
             dependencies=[Depends(_rate_limited("observations"))],
             responses={**FIELD_RESPONSES, **RATE_RESPONSES, **BODY_RESPONSES},
             summary="Store a scouting observation (idempotent on client_id)")
def post_observation(request: Request, obs: Observation) -> ObservationResult:
    _field_or_404(obs.field_id)
    stored_now = _store(request).add_observation(obs)
    return ObservationResult(stored=True, duplicate=not stored_now)


@router.get("/observations", response_model=list[Observation], tags=["scouting"],
            dependencies=[Depends(_require_edge_token)], responses=AUTH_RESPONSES,
            summary="Scouting observations, newest first (bearer token: they may contain GPS positions and notes)")
def get_observations(
    request: Request,
    field_id: Annotated[str | None, Query(max_length=128)] = None,
    limit: Annotated[int, Query(ge=1, le=5000)] = 500,
) -> list[Observation]:
    return _store(request).observations(field_id=field_id, limit=limit)


@router.get("/datasources", response_model=list[DataSourceRef], tags=["meta"],
            summary="Provenance of all data sources and models (transparency)")
def get_datasources() -> list[DataSourceRef]:
    return fusion.static_data_sources()


def _month_range(start: date, end: date, today: date) -> tuple[date, date]:
    """Upstream query range: whole calendar months (start of ``start``'s month to the end of ``end``'s
    month, at most ``today``), so arbitrary date ranges cannot multiply the STAC requests and cache files."""
    q_start = start.replace(day=1)
    nxt = (end.replace(day=1) + timedelta(days=32)).replace(day=1)
    return q_start, min(nxt - timedelta(days=1), max(today, end))


@router.get("/eo/scenes", tags=["earth observation"], dependencies=[Depends(_rate_limited("eo"))],
            responses={**FIELD_RESPONSES, **EO_RESPONSES, **RATE_RESPONSES},
            summary="Sentinel-2 scenes covering a field, discovered in the NOSTRADAMUS Data Cube STAC")
def get_eo_scenes(
    request: Request,
    field_id: str,
    start: Annotated[date | None, Query(description="YYYY-MM-DD; default end - 365 days")] = None,
    end: Annotated[date | None, Query(description="YYYY-MM-DD; default today")] = None,
    collection: Annotated[str, Query(pattern=r"^[A-Za-z0-9_.\-]{1,64}$")] = "s2_l2a",
    max_cloud: Annotated[float | None, Query(ge=0, le=100)] = None,
) -> list[dict[str, Any]]:
    field = _field_or_404(field_id)
    site = config.SITES.get(field.site_id)
    country = site.country if site is not None else "DE"
    end = end or fusion.today(field)
    start = start or (end - timedelta(days=365))
    if start > end:
        raise _unprocessable(("query", "start"), "start must not be after end", start.isoformat())
    if (end - start).days > EO_MAX_RANGE_DAYS:
        raise _unprocessable(("query", "start"), f"range longer than {EO_MAX_RANGE_DAYS} days", start.isoformat())
    q_start, q_end = _month_range(start, end, fusion.today(field))
    key = ("eo", field_id, q_start.isoformat(), q_end.isoformat(), collection, max_cloud)
    cache = _cache(request)
    cached = cache.get(key)
    if cached is not None:
        return _within(cached, start, end)
    try:
        client = make_stac_client(country)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail={"error": "eo_unavailable", "message": str(exc)}) from exc
    try:
        scenes = _scene_summaries(client, field.geometry, q_start, q_end, collection, max_cloud)
    except Exception as exc:  # noqa: BLE001 - offline / upstream errors become a graceful 503
        offline = type(exc).__name__ == "StacOfflineError" or config.OFFLINE
        raise HTTPException(status_code=503, detail={
            "error": "offline" if offline else "upstream_unavailable",
            "message": ("Offline and no cached NOSTRADAMUS Data Cube response for this query."
                        if offline else f"NOSTRADAMUS Data Cube STAC not reachable: {exc}"),
        }) from exc
    finally:
        close = getattr(client, "close", None)
        if callable(close):
            close()
    cache.set(key, scenes, EO_TTL_S)
    return _within(scenes, start, end)


def _within(scenes: list[dict[str, Any]], start: date, end: date) -> list[dict[str, Any]]:
    """Scenes acquired within ``[start, end]`` (summaries without a date are kept)."""
    out = []
    for sc in scenes:
        day = str(sc.get("date") or "")[:10]
        if not day or start.isoformat() <= day <= end.isoformat():
            out.append(sc)
    return out


@router.get("/i18n/{lang}", tags=["meta"], summary="Engine label catalogue (EN fallback merged in)")
def get_i18n(lang: str) -> dict[str, Any]:
    code = explain.normalize_lang(lang)
    return {"lang": code, "supported": list(explain.SUPPORTED_LANGS), "messages": explain.catalog(code)}


# ================================================================================================
# Application factory
# ================================================================================================
def create_app(*, db_path: str | Path | None = None, pwa_dir: str | Path | None = None,
               cloud_alert_rules: bool = True) -> FastAPI:
    """Build the FastAPI application (tests pass a temporary ``db_path`` / ``pwa_dir``)."""
    application = FastAPI(
        title="AgroDuet API",
        version=__version__,
        summary="Explainable drought x cereal-disease decision support (lab prototype, TRL 4)",
        description=(
            "Fuses drought early warning (NOSTRADAMUS M1 CDI when available, AgroDuet indicators until then) "
            "and cereal disease risk (NOSTRADAMUS M4 when available, transparent AgroDuet rules until then) into "
            "one field risk card with economically optimised, explainable actions. Heuristic parameters are "
            "labelled as such in every explanation."
        ),
        license_info={"name": "Apache-2.0", "url": "https://www.apache.org/licenses/LICENSE-2.0"},
        # no max_body_size: RequestBodyMiddleware enforces the 16 MB limit with the declared JSON 413 body
        docs_url=None,       # pinned Swagger UI below (FastAPI's default loads swagger-ui-dist@5 unpinned)
        redoc_url=None,
    )
    application.state.db_path = Path(db_path) if db_path is not None else default_db_path()
    application.state.store = None
    application.state.store_lock = threading.Lock()
    application.state.rules_lock = threading.Lock()
    application.state.cache = TTLCache()
    application.state.cloud_rules = cloud_alert_rules
    application.state.rate_limiter = RateLimiter(int(os.getenv("AGRODUET_RATE_LIMIT_PER_MIN", "60") or 0))
    application.add_exception_handler(RequestValidationError, _validation_error_handler)
    if os.getenv("AGRODUET_EDGE_AUTH", "").strip().lower() == "off" and not os.getenv("AGRODUET_EDGE_TOKEN"):
        log.warning("AGRODUET_EDGE_AUTH=off: edge uploads and the observation listing need no token (lab use only)")

    if os.getenv("AGRODUET_API_DOCS", "on").strip().lower() != "off":
        @application.get("/docs", include_in_schema=False)
        def swagger_ui() -> HTMLResponse:
            page = get_swagger_ui_html(openapi_url=application.openapi_url or "/openapi.json",
                                       title=f"{application.title} - Swagger UI",
                                       swagger_js_url=SWAGGER_JS[0], swagger_css_url=SWAGGER_CSS[0],
                                       swagger_favicon_url="/icons/icon-192.png")
            html = page.body.decode("utf-8")
            for url, sri in (SWAGGER_JS, SWAGGER_CSS):
                html = html.replace(f'"{url}"', f'"{url}" integrity="{sri}" crossorigin="anonymous"')
            return HTMLResponse(html)

    extra = [o.strip() for o in os.getenv("AGRODUET_CORS_ORIGINS", "").split(",") if o.strip()]
    application.add_middleware(   # CORS on /api/ only: no "Vary: Origin" on the PWA's static files (D1)
        ApiCORSMiddleware, allow_origins=extra, allow_origin_regex=_LOCAL_ORIGINS,
        allow_methods=["GET", "POST", "OPTIONS"], allow_headers=["*"], max_age=600,
    )
    application.add_middleware(RequestBodyMiddleware)
    application.add_middleware(SecurityHeadersMiddleware)
    application.include_router(router)

    static_dir = Path(pwa_dir) if pwa_dir is not None else default_pwa_dir()
    if static_dir.is_dir():
        application.mount("/", PwaStaticFiles(directory=str(static_dir), html=True), name="pwa")
    else:
        log.info("PWA folder %s not found; static files are not served", static_dir)
    return application


app = create_app()
