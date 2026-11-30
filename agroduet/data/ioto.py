# SPDX-License-Identifier: Apache-2.0
"""NOSTRADAMUS IoT Observatory (IoTO) adapter built on the official Python SDK.

The adapter wraps ``nostradamus_ioto_sdk.NostradamusClient`` (MIT, robotics-4-all/
nostradamus-ioto-sdk, package version 0.1.0; the installed code is identical to repository commit
068b4270) and maps AgroDuet :class:`~agroduet.models.EdgeEvent` objects to IoTO collection records
and back. A project **write** key is used for ingestion and a **read** key for queries; a **master**
key is only needed once to create the collection.

SDK calls and the HTTP requests they issue
------------------------------------------
=============================  ===================================================================
SDK call                        HTTP request (header ``X-API-Key: <key>``)
=============================  ===================================================================
``client.data.send``            ``POST /api/v1/projects/{pid}/collections/{cid}/send_data``,
                                JSON body = list of records (write key)
``client.data.get``             ``GET  /api/v1/projects/{pid}/collections/{cid}/get_data`` with
                                ``attributes`` (repeated), ``filters`` (JSON string) and
                                ``order_by`` (JSON string) query parameters (read key)
``client.collections.create``   ``POST /api/v1/projects/{pid}/collections`` (master key)
``client.health.health``        ``GET  /health``
=============================  ===================================================================

Server behaviour relied upon - read from the IoTO backend source (Cenotoo API,
robotics-4-all/cenotoo-api commit 499f4d29: ``routers/send_data.py``, ``routers/get_data.py``,
``utilities/collection_utils.py``, ``core/filters.py``) and from the SDK's plain-HTTP example
notebook; **not yet exercised against the live IoTO**, because project keys are issued at
onboarding:

* ``send_data`` validates each record against the collection schema (every non-system field
  required, no extra fields, ``null`` allowed except for ``key``/``timestamp``). One invalid record
  rejects the whole request with HTTP 400, so a request is all-or-nothing; success returns
  ``{"message", "processed_count"}`` (the SDK's ``data.send`` returns ``None``).
* The server adds a fresh UUID ``id`` to every record and the Cassandra primary key is
  ``((day, key), timestamp, id)``: re-sending an event creates a second row. IoTO is therefore *not*
  idempotent; every record carries the AgroDuet ``event_id`` and :meth:`IoTOAdapter.query_series`
  de-duplicates on it.
* Writes flow through Kafka into Cassandra, i.e. they become visible after a short delay.
* ``get_data`` filters: JSON list of ``{"property_name", "operator", "property_value"}`` combined
  with AND (operators ``eq, ne, lt, lte, gt, gte, in, contains, not_contains``; OR via
  ``{"operator": "or", "operands": [...]}``). The server reads at most 10 000 rows per query and
  applies that LIMIT *before* ordering, so larger windows are bisected until every window returns
  fewer rows than the cap. Timestamps come back as ISO strings without zone (UTC).
* Timestamp filter values use the CQL literal form ``2024-05-20T00:00:00+0000``.

Note: the SDK README shows filters as ``{"attribute", "value"}``; the backend source and the SDK's
HTTP notebook use ``property_name``/``property_value``, which is what this adapter sends.

Configuration (environment, never committed): ``NOSTRADAMUS_IOTO_URL`` (API origin, default = the
SDK's default deployment), ``NOSTRADAMUS_IOTO_PROJECT_ID``, ``NOSTRADAMUS_IOTO_WRITE_KEY``,
``NOSTRADAMUS_IOTO_READ_KEY``, ``NOSTRADAMUS_IOTO_MASTER_KEY`` (fallback for all three:
``NOSTRADAMUS_IOTO_API_KEY``), ``NOSTRADAMUS_IOTO_COLLECTION_ID`` (used by ``IoTOTransport``).
"""
from __future__ import annotations

import json
import logging
import math
import os
import uuid
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, get_args

import numpy as np
import pandas as pd

from .. import __version__, config
from ..models import EdgeEvent, EdgeVariable

__all__ = [
    "IoTOAdapter", "IoTOPushError", "IoTOConfigError", "IOTO_COLLECTION_SCHEMA",
    "CF_STANDARD_NAMES", "events_to_hourly_weather",
]

#: Default IoTO deployment used by the SDK itself (``NostradamusClient`` default ``base_url``).
SDK_DEFAULT_BASE_URL = "https://nostradamus-ioto.issel.ee.auth.gr"
#: Row cap of one ``get_data`` query in the Cenotoo backend (``MAX_FETCH`` in routers/get_data.py).
SERVER_ROW_CAP = 10_000

#: Collection schema (Cenotoo "simple schema": type names text/int/float/bool/timestamp).
#: ``key`` = device id; ``timestamp`` = reading time (UTC, second precision).
IOTO_COLLECTION_SCHEMA: dict[str, str] = {
    "key": "text", "timestamp": "timestamp",
    "variable": "text", "standard_name": "text", "value": "float", "unit": "text",
    "latitude": "float", "longitude": "float", "qc": "text", "seq": "int",
    "event_id": "text", "source": "text",
}
_QUERY_ATTRIBUTES = ["key", "timestamp", "variable", "value", "unit", "latitude", "longitude",
                     "qc", "seq", "event_id"]

#: AgroDuet edge variable -> CF standard name (``None`` = no name assigned). ``air_temperature``
#: and ``air_pressure`` were checked in the CF Standard Name Table v95 (2026-09-16); the others are
#: long-standing CF names (e.g. used for CMIP surface variables) and should be re-checked against the
#: table at onboarding. Leaf wetness has no CF name; for volumetric soil moisture at one depth no
#: name was verified, so none is claimed.
CF_STANDARD_NAMES: dict[str, str | None] = {
    "air_temperature": "air_temperature",
    "relative_humidity": "relative_humidity",
    "precipitation": "precipitation_amount",
    "leaf_wetness": None,
    "soil_moisture_10cm": None,
    "soil_moisture_30cm": None,
    "soil_moisture_50cm": None,
    "soil_temperature_10cm": "soil_temperature",
    "wind_speed": "wind_speed",
    "solar_radiation": "surface_downwelling_shortwave_flux_in_air",
    "air_pressure": "air_pressure",
}
_EDGE_VARIABLES = set(get_args(EdgeVariable))
log = logging.getLogger(__name__)
_EVENT_NS = uuid.UUID("2b7f5d1e-3c9a-5e47-8d10-6a4c2f9e8b33")


class IoTOConfigError(RuntimeError):
    """Missing project id / keys (raised before any network access)."""


class IoTOPushError(RuntimeError):
    """A multi-request push failed part-way; ``sent`` records were accepted before the failure."""

    def __init__(self, sent: int, cause: BaseException) -> None:
        super().__init__(f"IoTO push failed after {sent} records: {cause}")
        self.sent = sent
        self.cause = cause


def _utc(ts: datetime) -> datetime:
    return ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts.astimezone(timezone.utc)


def _cql_ts(ts: datetime) -> str:
    """CQL timestamp literal with explicit UTC zone, e.g. ``2024-05-20T00:00:00+0000``."""
    return _utc(ts).strftime("%Y-%m-%dT%H:%M:%S+0000")


class IoTOAdapter:
    """Push AgroDuet edge events to an IoTO collection and query them back (official SDK).

    Args:
        project_id: IoTO project UUID (env ``NOSTRADAMUS_IOTO_PROJECT_ID``).
        base_url: API origin without ``/api/v1`` (env ``NOSTRADAMUS_IOTO_URL``; a trailing
            ``/api/v1`` is stripped because the SDK adds it itself).
        write_key, read_key, master_key: project API keys (env, see module docstring).
        timeout, max_retries: passed to the SDK client (the SDK retries 408/429/5xx/connection
            errors with exponential backoff).
        batch_size: records per ``send_data`` request.
        window: initial query window; windows that hit the server row cap are bisected.
        server_row_cap: rows returned at most per ``get_data`` query by the server.
        client_kwargs: extra ``httpx.Client`` arguments for the SDK client (tests pass
            ``transport=httpx.MockTransport(...)``).
    """

    def __init__(self, project_id: str | None = None, *, base_url: str | None = None,
                 write_key: str | None = None, read_key: str | None = None,
                 master_key: str | None = None, timeout: float = 15.0, max_retries: int = 1,
                 batch_size: int = 500, window: timedelta = timedelta(days=7),
                 server_row_cap: int = SERVER_ROW_CAP, client_kwargs: dict[str, Any] | None = None,
                 source: str = f"agroduet-edge/{__version__}") -> None:
        fallback = config.IOTO_API_KEY or None
        self.project_id = project_id or os.getenv("NOSTRADAMUS_IOTO_PROJECT_ID", "")
        url = base_url or config.IOTO_BASE_URL or SDK_DEFAULT_BASE_URL
        url = url.rstrip("/")
        if url.endswith("/api/v1"):
            url = url[: -len("/api/v1")]
        self.base_url = url
        self._keys = {
            "write": write_key or os.getenv("NOSTRADAMUS_IOTO_WRITE_KEY") or fallback,
            "read": read_key or os.getenv("NOSTRADAMUS_IOTO_READ_KEY") or fallback,
            "master": master_key or os.getenv("NOSTRADAMUS_IOTO_MASTER_KEY") or fallback,
        }
        self.timeout = timeout
        self.max_retries = max_retries
        self.batch_size = batch_size
        self.window = window
        self.server_row_cap = server_row_cap
        self.client_kwargs = dict(client_kwargs or {})
        self.source = source
        self._clients: dict[str, Any] = {}
        self._use_attributes = True   # request only the AgroDuet columns (falls back on HTTP 422)
        self.stats: dict[str, int] = {"send_requests": 0, "records_sent": 0, "get_requests": 0,
                                      "rows_received": 0, "window_splits": 0}

    # ------------------------------------------------------------------ SDK clients
    def check_config(self, role: Literal["write", "read", "master"] = "write") -> None:
        """Raise :class:`IoTOConfigError` if the project id or the key for ``role`` is missing."""
        if not self.project_id:
            raise IoTOConfigError("IoTO project id missing (NOSTRADAMUS_IOTO_PROJECT_ID)")
        if not self._keys[role]:
            raise IoTOConfigError(f"IoTO {role} key missing (NOSTRADAMUS_IOTO_{role.upper()}_KEY "
                                  "or NOSTRADAMUS_IOTO_API_KEY)")

    def _client(self, role: Literal["write", "read", "master"]) -> Any:
        self.check_config(role)
        key = self._keys[role]
        if role not in self._clients:
            from nostradamus_ioto_sdk import NostradamusClient

            self._clients[role] = NostradamusClient(
                api_key=key, base_url=self.base_url, timeout=self.timeout,
                max_retries=self.max_retries, log_level="WARNING", **self.client_kwargs)
        return self._clients[role]

    def close(self) -> None:
        for client in self._clients.values():
            client.close()
        self._clients.clear()

    def __enter__(self) -> "IoTOAdapter":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ mapping
    def to_payload(self, ev: EdgeEvent) -> dict[str, Any]:
        """EdgeEvent -> IoTO record (all schema fields present; ``null`` where unknown)."""
        return {
            "key": ev.device_id,
            "timestamp": _utc(ev.ts).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "variable": ev.variable,
            "standard_name": CF_STANDARD_NAMES.get(ev.variable),
            "value": float(ev.value),
            "unit": ev.unit,
            "latitude": ev.lat,
            "longitude": ev.lon,
            "qc": ev.qc,
            "seq": int(ev.seq),
            "event_id": ev.event_id,
            "source": self.source,
        }

    @staticmethod
    def from_record(record: dict[str, Any]) -> EdgeEvent | None:
        """IoTO record -> EdgeEvent (``None`` for records that are not AgroDuet edge readings).

        Records written by other producers without ``event_id`` get a deterministic UUID-5 from
        (key, timestamp, variable, value), so repeated queries yield stable ids.
        """
        variable = record.get("variable")
        value = record.get("value")
        if variable not in _EDGE_VARIABLES or value is None:
            return None
        try:
            value = float(value)
            ts = pd.Timestamp(record["timestamp"])
        except (KeyError, TypeError, ValueError):
            return None
        if not math.isfinite(value):
            return None
        ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
        event_id = record.get("event_id") or str(uuid.uuid5(
            _EVENT_NS, f"{record.get('key')}|{ts.isoformat()}|{variable}|{value}"))
        qc = record.get("qc") if record.get("qc") in ("ok", "suspect", "bad") else "suspect"
        lat, lon = record.get("latitude"), record.get("longitude")
        return EdgeEvent(event_id=str(event_id), device_id=str(record.get("key") or "unknown"),
                         seq=int(record.get("seq") or 0), ts=ts.to_pydatetime(), variable=variable,
                         value=value, unit=str(record.get("unit") or ""),
                         lat=float(lat) if lat is not None else None,
                         lon=float(lon) if lon is not None else None, qc=qc)

    # ------------------------------------------------------------------ write
    def push_events(self, collection_id: str, events: Sequence[EdgeEvent]) -> int:
        """Send events with ``client.data.send`` in requests of ``batch_size`` records.

        Returns the number of records accepted (each request is all-or-nothing on the server).
        Raises the SDK exception if the first request fails, or :class:`IoTOPushError` (with the
        accepted count) if a later request fails.
        """
        if not events:
            return 0
        client = self._client("write")
        records = [self.to_payload(ev) for ev in events]
        sent = 0
        for i in range(0, len(records), self.batch_size):
            chunk = records[i:i + self.batch_size]
            try:
                client.data.send(self.project_id, collection_id, data=chunk)
            except Exception as exc:
                if sent:
                    raise IoTOPushError(sent, exc) from exc
                raise
            self.stats["send_requests"] += 1
            sent += len(chunk)
        self.stats["records_sent"] += sent
        return sent

    def create_collection(self, name: str = "agroduet_edge_events",
                          description: str = "AgroDuet edge sensor readings (one record per reading)",
                          tags: Sequence[str] = ("agroduet", "edge", "in-situ")) -> str:
        """Create the collection with :data:`IOTO_COLLECTION_SCHEMA` (master key); returns its id.

        Collection names may contain only latin letters, digits and underscores.
        """
        client = self._client("master")
        coll = client.collections.create(self.project_id, name=name, description=description,
                                         collection_schema=dict(IOTO_COLLECTION_SCHEMA), tags=list(tags))
        return str(coll.collection_id)

    def health(self) -> str:
        """``GET /health`` through the SDK (any key); returns the reported status string."""
        role = next((r for r in ("read", "write", "master") if self._keys[r]), "read")
        return self._client(role).health.health().status  # type: ignore[arg-type]

    # ------------------------------------------------------------------ read
    def _get_rows(self, client: Any, collection_id: str, filters: list[dict[str, Any]],
                  use_attributes: bool) -> list[dict[str, Any]]:
        self.stats["get_requests"] += 1
        resp = client.data.get(self.project_id, collection_id,
                               attributes=list(_QUERY_ATTRIBUTES) if use_attributes else None,
                               filters=filters,
                               order_by=json.dumps({"field": "timestamp", "order": "asc"}))
        self.stats["rows_received"] += len(resp.data)
        return list(resp.data)

    def _query_window(self, client: Any, collection_id: str, base_filters: list[dict[str, Any]],
                      w0: datetime, w1: datetime, depth: int = 0) -> list[dict[str, Any]]:
        filters = base_filters + [
            {"property_name": "timestamp", "operator": "gte", "property_value": _cql_ts(w0)},
            {"property_name": "timestamp", "operator": "lt", "property_value": _cql_ts(w1)},
        ]
        try:
            rows = self._get_rows(client, collection_id, filters, self._use_attributes)
        except Exception as exc:
            from nostradamus_ioto_sdk.exceptions import ValidationError as SdkValidationError

            if not (self._use_attributes and isinstance(exc, SdkValidationError)):
                raise
            self._use_attributes = False   # collection without some attribute: ask for all columns
            rows = self._get_rows(client, collection_id, filters, False)
        if len(rows) >= self.server_row_cap:
            if (w1 - w0) > timedelta(seconds=2) and depth < 30:
                self.stats["window_splits"] += 1
                mid = (w0 + (w1 - w0) / 2).replace(microsecond=0)
                return (self._query_window(client, collection_id, base_filters, w0, mid, depth + 1)
                        + self._query_window(client, collection_id, base_filters, mid, w1, depth + 1))
            self.stats["truncated_windows"] = self.stats.get("truncated_windows", 0) + 1
            log.warning("IoTO window %s..%s still returns %d rows (server cap); result may be truncated",
                        w0, w1, len(rows))
        return rows

    def query_records(self, collection_id: str, start: datetime, end: datetime, *,
                      variable: str | None = None, device_id: str | None = None) -> list[dict[str, Any]]:
        """Raw IoTO records with ``start <= timestamp <= end`` (second precision), via ``data.get``."""
        start, end = _utc(start), _utc(end)
        if end < start:
            raise ValueError("end must not be before start")
        client = self._client("read")
        base: list[dict[str, Any]] = []
        if variable is not None:
            base.append({"property_name": "variable", "operator": "eq", "property_value": variable})
        if device_id is not None:
            base.append({"property_name": "key", "operator": "eq", "property_value": device_id})
        self._use_attributes = True
        end_excl = end.replace(microsecond=0) + timedelta(seconds=1)
        rows: list[dict[str, Any]] = []
        w0 = start.replace(microsecond=0)
        while w0 < end_excl:
            w1 = min(w0 + self.window, end_excl)
            rows += self._query_window(client, collection_id, base, w0, w1)
            w0 = w1
        return rows

    def query_series(self, collection_id: str, variable: str, start: datetime, end: datetime, *,
                     device_id: str | None = None) -> pd.DataFrame:
        """Time series of one variable as a DataFrame.

        Index ``time`` (tz-aware UTC, sorted); columns ``value, unit, qc, device_id, event_id, seq``.
        Duplicate deliveries (same ``event_id``) are removed and the time range is re-checked on the
        client side.
        """
        rows = self.query_records(collection_id, start, end, variable=variable, device_id=device_id)
        events = [ev for ev in (self.from_record(r) for r in rows) if ev is not None]
        return events_to_frame(events, start, end, variable=variable)


def events_to_frame(events: Iterable[EdgeEvent], start: datetime | None = None,
                    end: datetime | None = None, *, variable: str | None = None) -> pd.DataFrame:
    """De-duplicated, time-sorted DataFrame of edge events (index ``time``, UTC)."""
    seen: set[str] = set()
    rows = []
    for ev in events:
        if ev.event_id in seen or (variable is not None and ev.variable != variable):
            continue
        seen.add(ev.event_id)
        rows.append({"time": _utc(ev.ts), "value": ev.value, "unit": ev.unit, "qc": ev.qc,
                     "device_id": ev.device_id, "event_id": ev.event_id, "seq": ev.seq,
                     "variable": ev.variable})
    cols = ["value", "unit", "qc", "device_id", "event_id", "seq", "variable"]
    if not rows:
        empty = pd.DataFrame(columns=cols, index=pd.DatetimeIndex([], tz="UTC", name="time"))
        return empty
    df = pd.DataFrame(rows).set_index("time").sort_index(kind="stable")
    df.index = pd.DatetimeIndex(df.index, tz="UTC", name="time") if df.index.tz is None else df.index
    if start is not None:
        df = df[df.index >= pd.Timestamp(_utc(start)).floor("s")]
    if end is not None:
        df = df[df.index <= pd.Timestamp(_utc(end))]
    return df[cols]


def events_to_hourly_weather(events: Iterable[EdgeEvent], utc_offset_hours: int | None = None) -> pd.DataFrame:
    """Aggregate in-situ edge readings to the contract's *hourly* weather DataFrame.

    Bridge for the cloud tier ("in the programme these are replaced by IoTO in-situ series"):
    index ``time`` in the SAME time reference as B1's hourly weather contract - tz-naive local
    *standard* time with a fixed UTC offset and no daylight-saving time (``agroduet.data.weather.
    utc_offset_hours``: UTC+1 at DLG, UTC+2 in Cyprus), so every day has 24 unique hours - labelled
    hour-ending like Open-Meteo's hourly sums: values of (h-1, h] are labelled h (Open-Meteo labels
    precipitation with the end of the preceding hour; instantaneous variables are represented by
    the mean of that hour). Columns ``temp`` (mean degC), ``rh`` (mean %), ``precip`` (sum mm),
    ``dewpoint`` (degC, Magnus formula from hourly temp/rh), ``wind`` (mean m/s), ``leaf_wet``
    (contract proxy: rh >= 90 % or precip >= 0.1 mm), ``sm_0_7`` (mean of ``soil_moisture_10cm`` - a
    10 cm probe used as proxy for the 0-7 cm layer, an approximation). Readings flagged ``bad`` are
    ignored. ``utc_offset_hours`` defaults to the weather contract's offset at the median event
    coordinates. (Fix 2026-11-30: a DST zone ("Europe/Berlin") shifted summer hours by +1 h relative
    to the contract and produced duplicate labels at the autumn clock change.)

    Raises:
        ValueError: no ``utc_offset_hours`` given and the events carry no coordinates.
    """
    events = list(events)
    if utc_offset_hours is None:
        coords = [(e.lat, e.lon) for e in events if e.lat is not None and e.lon is not None]
        if not coords:
            raise ValueError("utc_offset_hours is required when the events carry no coordinates")
        from .weather import utc_offset_hours as contract_offset

        lat = sorted(c[0] for c in coords)[len(coords) // 2]
        lon = sorted(c[1] for c in coords)[len(coords) // 2]
        utc_offset_hours = contract_offset(lat, lon)
    frame = events_to_frame(events)
    frame = frame[frame["qc"] != "bad"]
    cols = ["temp", "rh", "precip", "dewpoint", "wind", "leaf_wet", "sm_0_7"]
    if frame.empty:
        return pd.DataFrame(columns=cols, index=pd.DatetimeIndex([], name="time"))
    spec = {"air_temperature": ("temp", "mean"), "relative_humidity": ("rh", "mean"),
            "precipitation": ("precip", "sum"), "wind_speed": ("wind", "mean"),
            "soil_moisture_10cm": ("sm_0_7", "mean")}
    out = {}
    for var, (col, how) in spec.items():
        s = frame.loc[frame["variable"] == var, "value"].astype(float)
        if s.empty:
            continue
        r = s.resample("1h", label="right", closed="right")
        out[col] = r.sum(min_count=1) if how == "sum" else r.mean()
    hourly = pd.DataFrame(out)
    for col in cols:
        if col not in hourly:
            hourly[col] = np.nan
    t, rh = hourly["temp"], hourly["rh"].clip(lower=1.0, upper=100.0)
    a, b = 17.625, 243.04
    gamma = np.log(rh / 100.0) + a * t / (b + t)
    hourly["dewpoint"] = (b * gamma / (a - gamma)).round(2)
    wet = (hourly["rh"] >= 90.0) | (hourly["precip"].fillna(0.0) >= 0.1)
    hourly["leaf_wet"] = wet.astype(int).where(hourly["rh"].notna() | hourly["precip"].notna())
    hourly.index = (hourly.index.tz_convert("UTC").tz_localize(None)
                    + pd.Timedelta(hours=int(utc_offset_hours)))
    hourly.index.name = "time"
    if not hourly.index.is_unique:  # pragma: no cover - a fixed offset cannot create duplicates
        raise ValueError("hourly weather index is not unique")
    return hourly[cols]
