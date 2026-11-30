# SPDX-License-Identifier: Apache-2.0
"""Tests for :mod:`agroduet.data.ioto` (NOSTRADAMUS IoT Observatory adapter on the official SDK).

HTTP is mocked at the transport level: the real SDK client (``NostradamusClient``) is created with
an ``httpx.MockTransport`` whose handler emulates the IoTO backend as implemented in
robotics-4-all/cenotoo-api (``send_data`` schema validation and server-assigned ids, ``get_data``
filters, the 10 000-row fetch cap applied before ordering). Every request is therefore built by
the SDK itself. The live test at the end runs only with real credentials in the environment.
"""
from __future__ import annotations

import json
import os
import random
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import numpy as np
import pandas as pd
import pytest

from agroduet import config
from agroduet.data.ioto import (IOTO_COLLECTION_SCHEMA, IoTOAdapter, IoTOConfigError, IoTOPushError,
                                events_to_hourly_weather)
from agroduet.edge.buffer import RingBuffer
from agroduet.edge.node import EdgeNode
from agroduet.edge.simulate import SensorStream, SimClock
from agroduet.edge.transport import (FlakyTransport, IoTOTransport, TransportRejected,
                                     TransportUnavailable)
from agroduet.models import EdgeEvent

UTC = timezone.utc
T0 = datetime(2024, 5, 20, tzinfo=UTC)
PID = "550e8400-e29b-41d4-a716-446655440000"
CID = "660e8400-e29b-41d4-a716-446655440001"
WRITE, READ, MASTER = "w" * 32, "r" * 32, "m" * 32
SYSTEM = {"key", "timestamp", "day", "id"}


def validate_like_cenotoo(message: dict[str, Any], schema: dict[str, str]) -> tuple[bool, str]:
    """Port of ``validate_message_against_simple_schema`` (cenotoo-api routers/send_data.py)."""
    errors = []
    auto = {"key", "timestamp", "day"}
    required = set(schema) - auto
    fields = set(message) - auto
    if required - fields:
        errors.append(f"Missing required fields: {', '.join(sorted(required - fields))}")
    if fields - set(schema):
        errors.append(f"Extra fields not allowed: {', '.join(sorted(fields - set(schema)))}")
    for name, typ in schema.items():
        if name not in message:
            continue
        v = message[name]
        if v is None:
            if name in ("key", "timestamp"):
                errors.append(f"Field '{name}' cannot be null")
            continue
        if typ == "int" and not isinstance(v, int):
            errors.append(f"Field '{name}' should be integer")
        elif typ == "float" and not isinstance(v, (int, float)):
            errors.append(f"Field '{name}' should be number")
        elif typ == "text" and not isinstance(v, str):
            errors.append(f"Field '{name}' should be string")
        elif typ == "bool" and not isinstance(v, bool):
            errors.append(f"Field '{name}' should be boolean")
    return not errors, "; ".join(errors)


def _parse_ts(value: str) -> datetime:
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            dt = datetime.strptime(value, fmt)
            return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
        except ValueError:
            continue
    raise ValueError(value)


class FakeCenotoo:
    """httpx.MockTransport handler emulating the IoTO (Cenotoo) data endpoints."""

    def __init__(self, schema: dict[str, str] | None = None, row_cap: int = 10_000, seed: int = 0) -> None:
        full = schema or IOTO_COLLECTION_SCHEMA
        self.schema = {k: v for k, v in full.items() if k not in SYSTEM}   # fetch_collection_schema
        self.columns = set(self.schema) | SYSTEM
        self.rows: list[dict[str, Any]] = []
        self.requests: list[httpx.Request] = []
        self.row_cap = row_cap
        self.fail_send: dict[int, int] = {}      # send_data call index -> injected status code
        self.fail_get: list[int] = []
        self.send_calls = 0
        self.rng = random.Random(seed)

    @property
    def base(self) -> str:
        return f"/api/v1/projects/{PID}/collections/{CID}"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = request.headers.get("x-api-key")
        path = request.url.path
        if path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if path == self.base + "/send_data" and request.method == "POST":
            if key not in (WRITE, MASTER):
                return httpx.Response(403, json={"detail": "write access required"})
            idx = self.send_calls
            self.send_calls += 1
            if idx in self.fail_send:
                return httpx.Response(self.fail_send[idx], json={"detail": "injected failure"})
            data = json.loads(request.content)
            messages = [data] if isinstance(data, dict) else data
            invalid = []
            for i, m in enumerate(messages):
                ok, err = validate_like_cenotoo(m, self.schema)
                if ok:
                    try:
                        datetime.fromisoformat(m.get("timestamp", "").replace("Z", "+00:00"))
                    except ValueError:
                        ok, err = False, "Invalid timestamp format"
                if not ok:
                    invalid.append({"message_index": i, "error": err})
            if invalid:
                return httpx.Response(400, json={"detail": {"message": "Some messages failed schema validation",
                                                            "invalid_messages": invalid}})
            for m in messages:
                row = dict(m)
                ts = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
                row["timestamp"], row["day"], row["id"] = ts, ts.date().isoformat(), str(uuid.uuid4())
                self.rows.append(row)
            return httpx.Response(200, json={"message": "Data sent to collection successfully.",
                                             "processed_count": len(messages)})
        if path == self.base + "/get_data" and request.method == "GET":
            if key not in (READ, WRITE, MASTER):
                return httpx.Response(403, json={"detail": "read access required"})
            if self.fail_get:
                return httpx.Response(self.fail_get.pop(0), json={"detail": "injected"})
            params = request.url.params
            attributes = params.get_list("attributes")
            if attributes and any(a not in self.columns for a in attributes):
                return httpx.Response(422, json={"detail": "Attributes not in schema"})
            filters = json.loads(params["filters"]) if "filters" in params else []
            matches = [r for r in self.rows if all(self._match(r, f) for f in filters)]
            self.rng.shuffle(matches)                        # token order, not time order
            limit = int(params["limit"]) if "limit" in params else None
            fetched = matches[: min(limit, self.row_cap) if limit else self.row_cap]   # LIMIT first
            if "order_by" in params:
                ob = json.loads(params["order_by"])
                fetched.sort(key=lambda r: r[ob["field"]], reverse=ob["order"] == "desc")
            out = []
            for r in fetched:
                cols = attributes or list(r)
                out.append({c: (r[c].replace(tzinfo=None).isoformat() if c == "timestamp" else r.get(c))
                            for c in cols})
            return httpx.Response(200, json={"data": out, "total_count": len(fetched)})
        return httpx.Response(404, json={"detail": "not found"})

    @staticmethod
    def _match(row: dict[str, Any], f: dict[str, Any]) -> bool:
        if f["operator"] == "or":
            return any(FakeCenotoo._match(row, o) for o in f["operands"])
        name, op, value = f["property_name"], f["operator"], f["property_value"]
        actual = row.get(name)
        if name == "timestamp":
            value = _parse_ts(value)
        ops = {"eq": lambda a, b: a == b, "ne": lambda a, b: a != b, "lt": lambda a, b: a < b,
               "lte": lambda a, b: a <= b, "gt": lambda a, b: a > b, "gte": lambda a, b: a >= b,
               "in": lambda a, b: a in b}
        return actual is not None and ops[op](actual, value)

    def send_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith("/send_data")]

    def get_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith("/get_data")]


def adapter_for(fake: FakeCenotoo, **kw: Any) -> IoTOAdapter:
    kw.setdefault("max_retries", 0)
    return IoTOAdapter(PID, base_url="https://ioto.test", write_key=WRITE, read_key=READ,
                       master_key=MASTER, client_kwargs={"transport": httpx.MockTransport(fake)}, **kw)


def make_events(n: int, device: str = "dev-a", variable: str = "air_temperature",
                start: datetime = T0, step_min: int = 15, lat: float | None = 51.812) -> list[EdgeEvent]:
    return [EdgeEvent(event_id=str(uuid.uuid4()), device_id=device, seq=i + 1,
                      ts=start + timedelta(minutes=step_min * i), variable=variable,
                      value=round(10 + 5 * np.sin(i / 10), 3), unit="degC", lat=lat,
                      lon=11.707 if lat is not None else None) for i in range(n)]


# ================================================================================ mapping
def test_payload_matches_collection_schema_and_backend_validation() -> None:
    adapter = IoTOAdapter(PID, write_key=WRITE)
    e = make_events(1)[0].model_copy(update={"ts": datetime(2024, 5, 20, 6, 15, 30, 987000, tzinfo=UTC)})
    p = adapter.to_payload(e)
    assert set(p) == set(IOTO_COLLECTION_SCHEMA)
    assert p["key"] == "dev-a" and p["variable"] == "air_temperature" and p["unit"] == "degC"
    assert p["timestamp"] == "2024-05-20T06:15:30Z"                  # UTC, second precision
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z?", p["timestamp"])   # backend pattern
    assert p["standard_name"] == "air_temperature" and p["event_id"] == e.event_id
    assert p["latitude"] == 51.812 and isinstance(p["seq"], int) and isinstance(p["value"], float)
    schema = {k: v for k, v in IOTO_COLLECTION_SCHEMA.items() if k not in SYSTEM}
    assert validate_like_cenotoo(p, schema) == (True, "")
    no_pos = adapter.to_payload(make_events(1, lat=None)[0])
    assert no_pos["latitude"] is None and validate_like_cenotoo(no_pos, schema)[0]   # null allowed
    lw = adapter.to_payload(make_events(1, variable="leaf_wetness")[0])
    assert lw["standard_name"] is None


def test_from_record_round_trip_and_foreign_records() -> None:
    adapter = IoTOAdapter(PID)
    e = make_events(1)[0]
    rec = adapter.to_payload(e)
    rec["timestamp"] = rec["timestamp"].rstrip("Z")                   # backend returns naive UTC
    back = adapter.from_record(rec)
    assert back is not None and back.event_id == e.event_id and back.ts == e.ts
    assert (back.device_id, back.seq, back.variable, back.value, back.lat) == \
           (e.device_id, e.seq, e.variable, e.value, e.lat)
    foreign = {"key": "other", "timestamp": "2024-05-20T00:00:00", "variable": "wind_speed", "value": 3}
    a, b = adapter.from_record(foreign), adapter.from_record(dict(foreign))
    assert a is not None and a.event_id == b.event_id and a.qc == "suspect"   # stable synthetic id
    assert adapter.from_record({"key": "x", "timestamp": "2024-05-20T00:00:00", "variable": "co2",
                                "value": 400}) is None


# ================================================================================ push
def test_push_events_uses_sdk_send_data_with_write_key() -> None:
    fake = FakeCenotoo()
    adapter = adapter_for(fake, batch_size=500)
    events = make_events(1200)
    assert adapter.push_events(CID, events) == 1200
    reqs = fake.send_requests()
    assert len(reqs) == 3
    assert all(r.method == "POST" and r.url.host == "ioto.test" for r in reqs)
    assert all(r.url.path == f"/api/v1/projects/{PID}/collections/{CID}/send_data" for r in reqs)
    assert all(r.headers["x-api-key"] == WRITE for r in reqs)
    assert [len(json.loads(r.content)) for r in reqs] == [500, 500, 200]
    assert len(fake.rows) == 1200 and len({r["id"] for r in fake.rows}) == 1200
    assert adapter.stats["send_requests"] == 3


def test_schema_mismatch_is_rejected_and_nothing_is_stored() -> None:
    schema = dict(IOTO_COLLECTION_SCHEMA, battery="float")            # collection expects more
    fake = FakeCenotoo(schema=schema)
    transport = IoTOTransport(adapter_for(fake), collection_id=CID)
    with pytest.raises(TransportRejected):
        transport.send(make_events(5))
    assert fake.rows == []


def test_partial_push_confirms_only_the_accepted_prefix(tmp_path) -> None:
    fake = FakeCenotoo()
    fake.fail_send = {1: 503}                                         # 2nd request fails
    adapter = adapter_for(fake, batch_size=10)
    events = make_events(25)
    with pytest.raises(IoTOPushError) as err:
        adapter.push_events(CID, events)
    assert err.value.sent == 10
    fake.fail_send = {3: 503}
    confirmed = IoTOTransport(adapter, collection_id=CID).send(events)
    assert confirmed == [e.event_id for e in events[:10]]


def test_sdk_errors_map_to_transport_errors() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    offline = IoTOAdapter(PID, base_url="https://ioto.test", write_key=WRITE, max_retries=0,
                          client_kwargs={"transport": httpx.MockTransport(refuse)})
    with pytest.raises(TransportUnavailable):
        IoTOTransport(offline, collection_id=CID).send(make_events(2))
    for status, expected in ((503, TransportUnavailable), (429, TransportUnavailable),
                             (401, TransportRejected), (404, TransportRejected)):
        fake = FakeCenotoo()
        fake.fail_send = {0: status}
        with pytest.raises(expected):
            IoTOTransport(adapter_for(fake), collection_id=CID).send(make_events(2))
    bad_key = IoTOAdapter(PID, base_url="https://ioto.test", write_key=READ, max_retries=0,
                          client_kwargs={"transport": httpx.MockTransport(FakeCenotoo())})
    with pytest.raises(TransportRejected):                            # read key cannot write (403)
        IoTOTransport(bad_key, collection_id=CID).send(make_events(1))


def test_configuration_errors_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("NOSTRADAMUS_IOTO_PROJECT_ID", "NOSTRADAMUS_IOTO_WRITE_KEY", "NOSTRADAMUS_IOTO_READ_KEY",
                 "NOSTRADAMUS_IOTO_MASTER_KEY", "NOSTRADAMUS_IOTO_COLLECTION_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "IOTO_API_KEY", "")
    with pytest.raises(IoTOConfigError):                              # no project id
        IoTOAdapter(write_key=WRITE).push_events(CID, make_events(1))
    with pytest.raises(IoTOConfigError):                              # no write key
        IoTOAdapter(PID).push_events(CID, make_events(1))
    monkeypatch.setenv("NOSTRADAMUS_IOTO_PROJECT_ID", PID)
    monkeypatch.setenv("NOSTRADAMUS_IOTO_READ_KEY", READ)
    a = IoTOAdapter(base_url="https://ioto.example/api/v1/")
    assert a.project_id == PID and a.base_url == "https://ioto.example"   # SDK adds /api/v1 itself
    assert a._keys["read"] == READ and a._keys["write"] is None
    monkeypatch.delenv("NOSTRADAMUS_IOTO_READ_KEY")
    monkeypatch.setattr(config, "IOTO_API_KEY", "shared-key")        # single key fallback
    assert IoTOAdapter(PID)._keys == {"write": "shared-key", "read": "shared-key", "master": "shared-key"}
    with pytest.raises(ValueError):
        IoTOTransport(a, collection_id="")


def test_health_through_sdk() -> None:
    fake = FakeCenotoo()
    assert adapter_for(fake).health() == "ok"
    assert fake.requests[-1].url.path == "/health"


# ================================================================================ query
def test_query_series_dedupes_bisects_and_sorts() -> None:
    fake = FakeCenotoo(row_cap=50, seed=1)
    adapter = adapter_for(fake, server_row_cap=50, window=timedelta(days=1))
    data = {}
    for dev in ("dev-a", "dev-b"):
        for var in ("air_temperature", "relative_humidity"):
            data[(dev, var)] = make_events(288, device=dev, variable=var)
    for evs in data.values():
        adapter.push_events(CID, evs)
    adapter.push_events(CID, data[("dev-a", "air_temperature")][100:160])   # at-least-once re-send
    assert len(fake.rows) == 4 * 288 + 60

    df = adapter.query_series(CID, "air_temperature", T0, T0 + timedelta(hours=72), device_id="dev-a")
    expected = data[("dev-a", "air_temperature")]
    assert len(df) == 288 and df.index.is_monotonic_increasing and str(df.index.tz) == "UTC"
    assert list(df["event_id"]) == [e.event_id for e in expected]
    assert np.allclose(df["value"].to_numpy(), [e.value for e in expected])
    assert adapter.stats["window_splits"] > 0                          # cap hit -> windows bisected

    both = adapter.query_series(CID, "air_temperature", T0 + timedelta(hours=6), T0 + timedelta(hours=12))
    assert len(both) == 2 * 25 and set(both["device_id"]) == {"dev-a", "dev-b"}   # inclusive end

    req = fake.get_requests()[-1]
    assert req.headers["x-api-key"] == READ
    filters = json.loads(req.url.params["filters"])
    assert {"property_name", "operator", "property_value"} <= set(filters[0])
    ts_filters = [f for f in filters if f["property_name"] == "timestamp"]
    assert [f["operator"] for f in ts_filters] == ["gte", "lt"]
    assert all(re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+0000", f["property_value"])
               for f in ts_filters)
    assert json.loads(req.url.params["order_by"]) == {"field": "timestamp", "order": "asc"}
    assert "event_id" in req.url.params.get_list("attributes")


def test_query_falls_back_to_all_columns_for_foreign_collections() -> None:
    schema = {"key": "text", "timestamp": "timestamp", "variable": "text", "value": "float", "unit": "text"}
    fake = FakeCenotoo(schema=schema)
    for i in range(8):
        ts = T0 + timedelta(hours=i)
        fake.rows.append({"key": "probe-7", "timestamp": ts, "day": ts.date().isoformat(),
                          "id": str(uuid.uuid4()), "variable": "soil_moisture_10cm",
                          "value": 0.30 - i / 100, "unit": "m3 m-3"})
    df = adapter_for(fake).query_series(CID, "soil_moisture_10cm", T0, T0 + timedelta(hours=7))
    assert len(df) == 8 and df["value"].iloc[-1] == pytest.approx(0.23)
    assert [r.url.params.get_list("attributes") != [] for r in fake.get_requests()] == [True, False]


# ================================================================================ end to end
def test_edge_node_to_ioto_through_outage_with_lost_acks(tmp_path) -> None:
    """EdgeNode -> FlakyTransport(outage + lost acks) -> IoTOTransport -> fake IoTO -> query."""
    fake = FakeCenotoo(seed=2)
    adapter = adapter_for(fake, batch_size=200)
    clock = SimClock(T0)
    uplink = FlakyTransport(IoTOTransport(adapter, collection_id=CID), clock=clock, seed=5,
                            outages=[(T0 + timedelta(hours=6), T0 + timedelta(hours=30))], ack_loss_rate=0.2)
    stream = SensorStream(config.SITES["dlg-bernburg"], T0, 48, channels=11, seed=3)
    with RingBuffer(tmp_path / "e2e.sqlite") as buf:
        node = EdgeNode(stream.device_id, buf, uplink, 51.812, 11.707, clock=clock, batch_size=300)
        for ts, readings in stream:
            clock.now = ts
            for r in readings:
                node.ingest(r.variable, r.value, r.unit, ts)
            node.sync()
        for _ in range(100):
            if not len(buf):
                break
            clock.advance(600)
            node.sync()
        assert len(buf) == 0
    assert len(fake.rows) > 48 * 4 * 11                                 # IoTO stored re-deliveries
    for var in ("air_temperature", "soil_moisture_30cm", "leaf_wetness"):
        df = adapter.query_series(CID, var, T0, T0 + timedelta(hours=48), device_id=stream.device_id)
        assert len(df) == 192 and df["event_id"].is_unique
        expected = stream.data[var].to_numpy()
        assert np.allclose(df["value"].to_numpy(), expected)


def test_events_to_hourly_weather_contract_frame() -> None:
    evs = []
    seq = 0
    for k in range(12):                                                # 3 h of 15-min readings
        ts = T0 + timedelta(minutes=15 * (k + 1))
        for var, value, unit in (("air_temperature", 10.0 + k // 4, "degC"),
                                 ("relative_humidity", 95.0 if k < 4 else 70.0, "%"),
                                 ("precipitation", 0.1 if 4 <= k < 8 else 0.0, "mm"),
                                 ("wind_speed", 2.0, "m s-1"), ("soil_moisture_10cm", 0.3, "m3 m-3")):
            seq += 1
            evs.append(EdgeEvent(event_id=str(uuid.uuid4()), device_id="d", seq=seq, ts=ts,
                                 variable=var, value=value, unit=unit))
    evs.append(evs[0])                                                 # duplicate delivery ignored
    hourly = events_to_hourly_weather(evs, utc_offset_hours=1)
    assert list(hourly.columns) == ["temp", "rh", "precip", "dewpoint", "wind", "leaf_wet", "sm_0_7"]
    assert hourly.index.tz is None and hourly.index.name == "time"
    # (00:00, 01:00] UTC is labelled 01:00 UTC = 02:00 local standard time (UTC+1, no DST: B1 contract)
    assert list(hourly.index) == [pd.Timestamp("2024-05-20 02:00"), pd.Timestamp("2024-05-20 03:00"),
                                  pd.Timestamp("2024-05-20 04:00")]
    assert list(hourly["temp"]) == [10.0, 11.0, 12.0]
    assert list(hourly["precip"]) == pytest.approx([0.0, 0.4, 0.0])
    assert list(hourly["leaf_wet"]) == [1, 1, 0]                       # rh >= 90 or precip >= 0.1
    a, b = 17.625, 243.04
    g = np.log(0.70) + a * 12.0 / (b + 12.0)
    assert hourly["dewpoint"].iloc[2] == pytest.approx(b * g / (a - g), abs=0.01)


def test_events_to_hourly_weather_uses_the_contract_offset_across_the_dst_change() -> None:
    """Regression (review 2026-11-30): with "Europe/Berlin" the autumn clock change produced a duplicate
    02:00 label (and summer hours were shifted by +1 h against B1's fixed UTC+1 contract)."""
    lat, lon = config.SITES["dlg-bernburg"].lat, config.SITES["dlg-bernburg"].lon
    start = datetime(2024, 10, 26, 22, 0, tzinfo=UTC)
    evs = [EdgeEvent(event_id=str(uuid.uuid4()), device_id="d", seq=k + 1, ts=start + timedelta(hours=k),
                     variable="air_temperature", value=8.0, unit="degC", lat=lat, lon=lon) for k in range(6)]
    hourly = events_to_hourly_weather(evs)                       # offset from the coordinates: UTC+1
    assert hourly.index.is_unique
    assert [t.strftime("%m-%d %H:%M") for t in hourly.index] == [
        "10-26 23:00", "10-27 00:00", "10-27 01:00", "10-27 02:00", "10-27 03:00", "10-27 04:00"]
    with pytest.raises(ValueError):
        events_to_hourly_weather([e.model_copy(update={"lat": None, "lon": None}) for e in evs])


# ================================================================================ live (optional)
@pytest.mark.network
def test_live_ioto_health_and_query() -> None:
    """Runs only with real onboarding credentials; read-only."""
    needed = ("NOSTRADAMUS_IOTO_PROJECT_ID", "NOSTRADAMUS_IOTO_READ_KEY", "NOSTRADAMUS_IOTO_COLLECTION_ID")
    if not all(os.getenv(n) for n in needed):
        pytest.skip("IoTO credentials not configured (issued at NOSTRADAMUS onboarding)")
    adapter = IoTOAdapter()
    assert adapter.health()
    end = datetime.now(UTC)
    rows = adapter.query_records(os.environ["NOSTRADAMUS_IOTO_COLLECTION_ID"], end - timedelta(days=1), end)
    assert isinstance(rows, list)
