# SPDX-License-Identifier: Apache-2.0
"""T5 - interoperability smoke tests: NOSTRADAMUS STAC (live), OpenAPI document, IoTO adapter vs SDK (mocked).

A. **Live STAC discovery** against the NOSTRADAMUS Data Cube Explorer STAC APIs of Germany and Cyprus
   (``config.NOSTRADAMUS_DC_STAC``): landing page (``stac_version``, ``conformsTo``), collections, and the
   ``s2_l2a`` items over each demonstration site for calendar year 2024, counted with an independent raw
   ``httpx`` client (``/collections/s2_l2a/items?bbox=&datetime=&limit=500`` + ``next`` links) and
   cross-checked with AgroDuet's own client (``agroduet.data.stac_eo.NostradamusStac``, empty temporary
   cache so that it really goes to the network). bbox = bounding box of the site's demo field polygons.
B. **OpenAPI**: ``/openapi.json`` of the real app (in-process ``TestClient``) validated with
   ``openapi-spec-validator`` (OpenAPI 3.1 meta-schema); coverage of the endpoints listed in
   ``docs/CONTRACT.md``; real responses of 12 calls validated against the response schemas declared in
   the document (``openapi-schema-validator`` OAS 3.1), including error responses.
C. **IoTO adapter vs official SDK** (no live IoTO: keys are issued at onboarding): the HTTP requests that
   ``agroduet.data.ioto.IoTOAdapter`` makes through ``nostradamus_ioto_sdk`` are captured with
   ``httpx.MockTransport`` and compared with (1) the SDK's own path templates and ``X-API-Key`` header,
   (2) the SDK's generated request model ``CollectionCreateRequest``, (3) the declared collection schema
   types, (4) byte-for-byte the request produced by calling the SDK directly with independently built
   records, and (5) the key role (write/read/master) per operation. Keys and ids are fake test values.

Output: ``validation/results/tech_t5_interop.json`` and ``tech_t5_openapi.json`` (the document checked).
Usage::

    .venv/Scripts/python.exe validation/tech/t5_interop.py
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
import uuid
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit, urlunsplit

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import RESULTS_DIR, ROOT, machine_info, now_iso, pkg_versions, rel, write_json  # noqa: E402

from agroduet import config  # noqa: E402

OUT = RESULTS_DIR / "tech_t5_interop.json"
OUT_SPEC = RESULTS_DIR / "tech_t5_openapi.json"
YEAR = 2024


# =========================================================================================== A. STAC
def site_bbox(site_id: str) -> tuple[float, float, float, float]:
    xs, ys = [], []
    for f in config.FIELDS.values():
        if f.site_id == site_id:
            for x, y in f.geometry["coordinates"][0]:
                xs.append(x)
                ys.append(y)
    return min(xs), min(ys), max(xs), max(ys)


def raw_stac_count(base: str, bbox: tuple[float, float, float, float], site_point: tuple[float, float]) -> dict[str, Any]:
    from shapely.geometry import Point, shape

    out: dict[str, Any] = {"base": base, "requests": 0, "bytes": 0}
    t0 = time.perf_counter()
    base_parts = urlsplit(base)
    with httpx.Client(timeout=90.0, follow_redirects=True, headers={"Accept": "application/geo+json, application/json"}) as c:
        def get(url: str, params: dict | None = None) -> dict[str, Any]:
            r = c.get(url, params=params)
            out["requests"] += 1
            out["bytes"] += len(r.content)
            r.raise_for_status()
            return r.json()
        landing = get(base)
        out["landing"] = {"stac_version": landing.get("stac_version"), "type": landing.get("type"),
                          "title": landing.get("title"), "conformsTo_count": len(landing.get("conformsTo", []) or []),
                          "conforms_item_search": any("item-search" in u for u in landing.get("conformsTo", []) or []),
                          "conforms_ogcapi_features": any("ogcapi-features" in u for u in landing.get("conformsTo", []) or [])}
        cols = get(base + "/collections")
        ids = [col.get("id") for col in cols.get("collections", [])]
        out["collections"] = ids
        s2 = next((col for col in cols.get("collections", []) if col.get("id") == "s2_l2a"), None)
        out["s2_l2a_present"] = s2 is not None
        if s2 is None:
            out["wall_s"] = round(time.perf_counter() - t0, 2)
            return out
        out["s2_l2a_temporal_extent"] = (s2.get("extent", {}).get("temporal", {}) or {}).get("interval")
        out["s2_l2a_spatial_extent"] = (s2.get("extent", {}).get("spatial", {}) or {}).get("bbox")
        params: dict[str, Any] | None = {"bbox": ",".join(f"{v:.6f}" for v in bbox),
                                         "datetime": f"{YEAR}-01-01T00:00:00Z/{YEAR}-12-31T23:59:59Z", "limit": 500}
        url: str | None = base + "/collections/s2_l2a/items"
        feats: list[dict[str, Any]] = []
        matched = None
        pages = 0
        seen: set[str] = set()
        while url and pages < 100:
            body = get(url, params)
            pages += 1
            if matched is None:
                matched = body.get("numberMatched", body.get("context", {}).get("matched") if isinstance(body.get("context"), dict) else None)
            feats.extend(body.get("features", []))
            nxt = next((l.get("href") for l in body.get("links", []) if l.get("rel") == "next"), None)
            if not nxt:
                break
            nxt = urljoin(url, nxt)
            p = urlsplit(nxt)
            if p.netloc == base_parts.netloc and p.scheme != base_parts.scheme:   # server emits http:// links
                nxt = urlunsplit((base_parts.scheme, p.netloc, p.path, p.query, p.fragment))
            if nxt in seen:
                break
            seen.add(nxt)
            url, params = nxt, None
    pt = Point(*site_point)
    uniq = {f["id"]: f for f in feats}
    covering = [f for f in uniq.values() if f.get("geometry") and shape(f["geometry"]).contains(pt)]
    dts = Counter((f.get("properties", {}).get("datetime") or "")[:10] for f in uniq.values())
    months = Counter((f.get("properties", {}).get("datetime") or "")[:7] for f in uniq.values())
    tiles = Counter(f.get("properties", {}).get("odc:region_code") or f.get("properties", {}).get("s2:mgrs_tile")
                    or "?" for f in uniq.values())
    clouds = [f["properties"].get("eo:cloud_cover") for f in uniq.values() if f.get("properties", {}).get("eo:cloud_cover") is not None]
    out.update({"pages": pages, "items_returned": len(feats), "unique_item_ids": len(uniq), "numberMatched": matched,
                "items_footprint_covering_site_point": len(covering),
                "distinct_acquisition_dates": len([d for d in dts if d]),
                "distinct_acquisition_dates_covering_site": len({(f["properties"].get("datetime") or "")[:10] for f in covering}),
                "items_with_cloud_cover_le_40": sum(1 for c in clouds if c <= 40),
                "items_per_month": dict(sorted(months.items())), "tiles": dict(tiles),
                "products": dict(Counter(f.get("properties", {}).get("odc:product") for f in uniq.values())),
                "example_item_id": next(iter(uniq), None), "wall_s": round(time.perf_counter() - t0, 2),
                "_ids": sorted(uniq)})
    return out


def library_count(base: str, bbox: tuple[float, float, float, float]) -> dict[str, Any]:
    from agroduet.data.stac_eo import NostradamusStac

    with tempfile.TemporaryDirectory(prefix="agroduet-t5-stac-") as tmp:
        cli = NostradamusStac(base, cache_dir=tmp, offline=False)
        try:
            t0 = time.perf_counter()
            items = cli.search("s2_l2a", bbox, date(YEAR, 1, 1), date(YEAR, 12, 31), limit=500)
            return {"items": len(items), "ids": sorted(i["id"] for i in items), "stats": dict(cli.stats),
                    "last_search": cli.last_search, "wall_s": round(time.perf_counter() - t0, 2)}
        finally:
            cli.close()


def stac_part() -> dict[str, Any]:
    res: dict[str, Any] = {}
    for country, site_id in (("germany", "dlg-bernburg"), ("cyprus", "ari-acheleia")):
        base = config.NOSTRADAMUS_DC_STAC[country]
        site = config.SITES[site_id]
        bbox = site_bbox(site_id)
        entry: dict[str, Any] = {"site": site_id, "bbox_demo_fields": [round(v, 6) for v in bbox],
                                 "site_point_lon_lat": [site.lon, site.lat]}
        try:
            raw = raw_stac_count(base, bbox, (site.lon, site.lat))
            raw_ids = set(raw.pop("_ids", []))
            entry["raw_client"] = raw
            if raw.get("s2_l2a_present"):
                lib = library_count(base, bbox)
                lib_ids = set(lib.pop("ids"))
                entry["agroduet_client"] = lib
                entry["same_item_ids_raw_vs_agroduet"] = raw_ids == lib_ids
                entry["ids_only_raw"] = len(raw_ids - lib_ids)
                entry["ids_only_agroduet"] = len(lib_ids - raw_ids)
        except Exception as exc:  # noqa: BLE001 - record, do not hide
            entry["error"] = f"{type(exc).__name__}: {exc}"[:500]
        res[country] = entry
    return res


# =========================================================================================== B. OpenAPI
CONTRACT_ROW = re.compile(r"^\|\s*(GET|POST)\s*\|\s*`([^`]+)`", re.M)


def openapi_part() -> dict[str, Any]:
    from fastapi.testclient import TestClient
    from openapi_schema_validator import OAS31Validator
    from openapi_spec_validator import OpenAPIV31SpecValidator, validate

    from agroduet.api.main import create_app

    out: dict[str, Any] = {}
    # lab run: open the token-protected endpoints (closed without AGRODUET_EDGE_TOKEN since 2026-11-30), so
    # the success responses of POST /edge/events and GET /observations are checked against their schemas
    if not os.getenv("AGRODUET_EDGE_TOKEN"):
        os.environ.setdefault("AGRODUET_EDGE_AUTH", "off")
    out["edge_auth"] = "token" if os.getenv("AGRODUET_EDGE_TOKEN") else os.getenv("AGRODUET_EDGE_AUTH", "")
    with tempfile.TemporaryDirectory(prefix="agroduet-t5-api-") as tmp:
        app = create_app(db_path=Path(tmp) / "api.db", pwa_dir=Path(tmp) / "no-pwa")
        with TestClient(app) as client:
            r = client.get("/openapi.json")
            spec = r.json()
            write_json(OUT_SPEC, spec)
            out["document"] = {"status": r.status_code, "content_type": r.headers.get("content-type"),
                               "openapi": spec.get("openapi"), "title": spec.get("info", {}).get("title"),
                               "version": spec.get("info", {}).get("version"), "paths": len(spec.get("paths", {})),
                               "operations": sum(len([m for m in v if m in ("get", "post", "put", "delete", "patch")])
                                                 for v in spec.get("paths", {}).values()),
                               "component_schemas": len(spec.get("components", {}).get("schemas", {})),
                               "saved_as": rel(OUT_SPEC)}
            try:
                validate(spec)                                     # auto-detects 3.1 -> OpenAPIV31SpecValidator
                errs = list(OpenAPIV31SpecValidator(spec).iter_errors())
                out["spec_validation"] = {"validator": "openapi-spec-validator OpenAPIV31SpecValidator",
                                          "valid": not errs, "errors": [str(e)[:300] for e in errs[:5]]}
            except Exception as exc:  # noqa: BLE001
                out["spec_validation"] = {"valid": False, "error": f"{type(exc).__name__}: {str(exc)[:500]}"}
            # contract coverage
            contract = (ROOT / "docs" / "CONTRACT.md").read_text(encoding="utf-8")
            listed = sorted({(m, p.split("?")[0]) for m, p in CONTRACT_ROW.findall(contract)})
            spec_ops = {(m.upper(), p) for p, v in spec.get("paths", {}).items() for m in v}
            out["contract_coverage"] = {
                "contract_endpoints": len(listed),
                "in_openapi": [f"{m} {p}" for m, p in listed if (m, p) in spec_ops],
                "missing_from_openapi": [f"{m} {p}" for m, p in listed if (m, p) not in spec_ops],
                "note": "GET / (static PWA mount) is not an API operation and is expected to be absent",
            }
            # responses vs declared schemas
            now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
            ev = [{"event_id": str(uuid.uuid4()), "device_id": "t5-dev", "seq": i + 1, "ts": now,
                   "variable": "air_temperature", "value": 12.5 + i, "unit": "degC"} for i in range(2)]
            obs = {"client_id": str(uuid.uuid4()), "field_id": "dlg-ww-01", "observed_at": now, "kind": "disease",
                   "disease": "septoria_tritici", "severity": 2, "zadoks": 31, "note": "T5 schema check"}
            calls = [
                ("get", "/api/v1/health", None, "/api/v1/health"),
                ("get", "/api/v1/sites", None, "/api/v1/sites"),
                ("get", "/api/v1/fields", None, "/api/v1/fields"),
                ("get", "/api/v1/fields/dlg-ww-01/riskcard?date=2024-05-20&lang=de", None, "/api/v1/fields/{field_id}/riskcard"),
                ("get", "/api/v1/fields/dlg-ww-01/timeseries?start=2024-04-01&end=2024-05-31", None, "/api/v1/fields/{field_id}/timeseries"),
                ("post", "/api/v1/edge/events", ev, "/api/v1/edge/events"),
                ("get", "/api/v1/edge/alerts?device_id=t5-dev", None, "/api/v1/edge/alerts"),
                ("post", "/api/v1/observations", obs, "/api/v1/observations"),
                ("get", "/api/v1/observations?field_id=dlg-ww-01", None, "/api/v1/observations"),
                ("get", "/api/v1/datasources", None, "/api/v1/datasources"),
                ("get", "/api/v1/i18n/lt", None, "/api/v1/i18n/{lang}"),
                ("get", "/api/v1/fields/dlg-ww-01/riskcard?date=2099-01-01", None, "/api/v1/fields/{field_id}/riskcard"),
                ("get", "/api/v1/fields/no-such-field/riskcard?date=2024-05-20", None, "/api/v1/fields/{field_id}/riskcard"),
                ("get", "/api/v1/fields/dlg-ww-01/riskcard?date=not-a-date", None, "/api/v1/fields/{field_id}/riskcard"),
            ]
            checks = []
            for method, url, body, tmpl in calls:
                resp = client.request(method.upper(), url, json=body)
                op = spec["paths"][tmpl][method]
                declared = op.get("responses", {})
                code = str(resp.status_code)
                entry = {"call": f"{method.upper()} {url}", "status": resp.status_code,
                         "status_declared_in_openapi": code in declared, "declared_statuses": sorted(declared)}
                schema = (declared.get(code, {}).get("content", {}).get("application/json", {}) or {}).get("schema")
                if schema is not None:
                    full = dict(schema)
                    full["components"] = spec.get("components", {})
                    errs = sorted(OAS31Validator(full).iter_errors(resp.json()), key=lambda e: list(e.path))
                    entry["body_valid_against_declared_schema"] = not errs
                    if errs:
                        entry["first_error"] = f"{list(errs[0].path)}: {errs[0].message[:200]}"
                        entry["body_excerpt"] = resp.text[:160]
                elif code in declared:
                    entry["body_valid_against_declared_schema"] = None   # no JSON schema declared (e.g. {} for free-form)
                checks.append(entry)
            out["response_conformance"] = {
                "calls": checks,
                "success_responses_valid": all(c.get("body_valid_against_declared_schema") is not False
                                               for c in checks if c["status"] < 400),
                "error_responses_with_undeclared_status": [c["call"] for c in checks
                                                          if c["status"] >= 400 and not c["status_declared_in_openapi"]],
                "error_responses_not_matching_declared_schema": [c["call"] for c in checks
                                                                 if c["status"] >= 400 and c.get("body_valid_against_declared_schema") is False],
            }
    return out


# =========================================================================================== C. IoTO
PID = str(uuid.uuid5(uuid.NAMESPACE_URL, "agroduet-t5-fake-project"))
CID = str(uuid.uuid5(uuid.NAMESPACE_URL, "agroduet-t5-fake-collection"))
FAKE_KEYS = {"write": "t5-fake-write-key", "read": "t5-fake-read-key", "master": "t5-fake-master-key"}
BASE = "https://ioto.example.invalid"   # never contacted: every request ends in httpx.MockTransport
SDK_PATH = {"send": re.compile(r"^/api/v1/projects/[0-9a-f-]{36}/collections/[0-9a-f-]{36}/send_data$"),
            "get": re.compile(r"^/api/v1/projects/[0-9a-f-]{36}/collections/[0-9a-f-]{36}/get_data$"),
            "create": re.compile(r"^/api/v1/projects/[0-9a-f-]{36}/collections$"), "health": re.compile(r"^/health$")}


class FakeIoTO:
    """MockTransport handler: records requests, answers like the SDK's response models expect."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.rows: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path.endswith("/send_data") and request.method == "POST":
            body = json.loads(request.content)
            self.rows.extend(body if isinstance(body, list) else [body])
            return httpx.Response(200, json={"message": "ok", "processed_count": len(body)})
        if path.endswith("/get_data") and request.method == "GET":
            data = [{k: r[k] for k in r} | {"id": str(uuid.uuid4())} for r in self.rows]
            return httpx.Response(200, json={"data": data, "total_count": len(data)})
        if path.endswith("/collections") and request.method == "POST":
            b = json.loads(request.content)
            return httpx.Response(200, json={"collection_name": b["name"], "collection_id": CID, "project_id": PID,
                                             "project_name": "t5", "organization_id": PID, "organization_name": "t5",
                                             "description": b["description"], "tags": b["tags"],
                                             "creation_date": "2026-11-30", "collection_schema": b["collection_schema"]})
        if path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(404, json={"detail": "not found"})


def independent_record(ev: Any, source: str, cf: dict[str, str | None]) -> dict[str, Any]:
    """Record built from the documented collection schema (field list/types), not via the adapter."""
    ts = ev.ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"key": ev.device_id, "timestamp": ts, "variable": ev.variable, "standard_name": cf.get(ev.variable),
            "value": float(ev.value), "unit": ev.unit, "latitude": ev.lat, "longitude": ev.lon, "qc": ev.qc,
            "seq": int(ev.seq), "event_id": ev.event_id, "source": source}


def type_ok(value: Any, typ: str) -> bool:
    if value is None:
        return True
    if typ == "text":
        return isinstance(value, str)
    if typ == "float":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if typ == "int":
        return isinstance(value, int) and not isinstance(value, bool)
    if typ == "bool":
        return isinstance(value, bool)
    if typ == "timestamp":
        try:
            datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return True
        except ValueError:
            return False
    return False


def ioto_part() -> dict[str, Any]:
    from nostradamus_ioto_sdk import NostradamusClient
    from nostradamus_ioto_sdk.models._generated import CollectionCreateRequest

    from agroduet.data.ioto import CF_STANDARD_NAMES, IOTO_COLLECTION_SCHEMA, IoTOAdapter
    from agroduet.models import EdgeEvent

    t0 = datetime(2024, 5, 20, tzinfo=timezone.utc)
    variables = ["air_temperature", "relative_humidity", "precipitation", "leaf_wetness", "soil_moisture_10cm"]
    events = [EdgeEvent(event_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"t5-{i}")), device_id="t5-gw-01", seq=i + 1,
                        ts=t0 + timedelta(minutes=15 * (i // 5)), variable=variables[i % 5], value=float(i % 17) / 2,
                        unit={"air_temperature": "degC", "relative_humidity": "%", "precipitation": "mm",
                              "leaf_wetness": "1", "soil_moisture_10cm": "m3 m-3"}[variables[i % 5]],
                        lat=51.812, lon=11.707) for i in range(750)]
    fake = FakeIoTO()
    adapter = IoTOAdapter(PID, base_url=BASE, write_key=FAKE_KEYS["write"], read_key=FAKE_KEYS["read"],
                          master_key=FAKE_KEYS["master"], batch_size=500, max_retries=0,
                          client_kwargs={"transport": httpx.MockTransport(fake)})
    out: dict[str, Any] = {"sdk": pkg_versions(["nostradamus-ioto-sdk"]), "fake_base_url": BASE,
                           "keys_and_ids": "fake test values; every request is answered by httpx.MockTransport"}
    try:
        sent = adapter.push_events(CID, events)
        n_send = len(fake.requests)
        series = adapter.query_series(CID, "air_temperature", t0, t0 + timedelta(days=1), device_id="t5-gw-01")
        n_get = len(fake.requests) - n_send
        coll_id = adapter.create_collection()
        health = adapter.health()
    finally:
        adapter.close()
    reqs = fake.requests
    send_reqs = [r for r in reqs if r.url.path.endswith("/send_data")]
    get_reqs = [r for r in reqs if r.url.path.endswith("/get_data")]
    create_reqs = [r for r in reqs if r.method == "POST" and r.url.path.endswith("/collections")]
    health_reqs = [r for r in reqs if r.url.path == "/health"]
    role_of = {v: k for k, v in FAKE_KEYS.items()}
    # 3. schema types of every pushed record
    schema_errors = []
    for r in send_reqs:
        for rec in json.loads(r.content):
            if set(rec) != set(IOTO_COLLECTION_SCHEMA):
                schema_errors.append({"keys_diff": sorted(set(rec) ^ set(IOTO_COLLECTION_SCHEMA))})
            for k, typ in IOTO_COLLECTION_SCHEMA.items():
                if not type_ok(rec.get(k), typ) or (k in ("key", "timestamp") and rec.get(k) is None):
                    schema_errors.append({"field": k, "type": typ, "value": rec.get(k)})
    # 4. the same records sent by calling the SDK directly
    fake2 = FakeIoTO()
    direct = NostradamusClient(api_key=FAKE_KEYS["write"], base_url=BASE, max_retries=0,
                               transport=httpx.MockTransport(fake2))
    try:
        recs = [independent_record(ev, adapter.source, CF_STANDARD_NAMES) for ev in events]
        for i in range(0, len(recs), 500):
            direct.data.send(PID, CID, data=recs[i:i + 500])
    finally:
        direct.close()

    def shape(r: httpx.Request) -> dict[str, Any]:
        return {"method": r.method, "url": str(r.url), "x_api_key": r.headers.get("x-api-key"),
                "content_type": r.headers.get("content-type"), "body": r.content}
    identical = (len(send_reqs) == len(fake2.requests)
                 and all(shape(a) == shape(b) for a, b in zip(send_reqs, fake2.requests)))
    # 2. collection creation body vs the SDK's generated request model
    create_body = json.loads(create_reqs[0].content) if create_reqs else {}
    try:
        CollectionCreateRequest.model_validate(create_body)
        create_model_ok = True
    except Exception:  # noqa: BLE001
        create_model_ok = False
    q = parse_qs(urlsplit(str(get_reqs[0].url)).query) if get_reqs else {}
    filters = json.loads(q.get("filters", ["[]"])[0])
    out.update({
        "push_events": {"events": len(events), "accepted_records": sent, "requests": n_send,
                        "records_per_request": [len(json.loads(r.content)) for r in send_reqs],
                        "method_path_ok": all(r.method == "POST" and SDK_PATH["send"].match(r.url.path) for r in send_reqs),
                        "key_role": sorted({role_of.get(r.headers.get("x-api-key"), "?") for r in send_reqs}),
                        "content_type": sorted({r.headers.get("content-type") for r in send_reqs}),
                        "records_match_collection_schema": not schema_errors, "schema_errors": schema_errors[:5],
                        "identical_to_direct_sdk_call_with_independent_records": identical},
        "query_series": {"requests": n_get, "rows_returned_as_frame": len(series),
                         "method_path_ok": all(r.method == "GET" and SDK_PATH["get"].match(r.url.path) for r in get_reqs),
                         "key_role": sorted({role_of.get(r.headers.get("x-api-key"), "?") for r in get_reqs}),
                         "query_params": sorted(q), "attributes": q.get("attributes"),
                         "filters": filters, "order_by": q.get("order_by"),
                         "filters_use_property_name_operator_value": all(set(f) == {"property_name", "operator", "property_value"}
                                                                         for f in filters)},
        "create_collection": {"requests": len(create_reqs), "collection_id": coll_id,
                              "method_path_ok": all(SDK_PATH["create"].match(r.url.path) for r in create_reqs),
                              "key_role": sorted({role_of.get(r.headers.get("x-api-key"), "?") for r in create_reqs}),
                              "body_valid_against_sdk_CollectionCreateRequest": create_model_ok,
                              "schema_sent_equals_IOTO_COLLECTION_SCHEMA": create_body.get("collection_schema") == IOTO_COLLECTION_SCHEMA},
        "health": {"status": health, "requests": len(health_reqs),
                   "method_path_ok": all(r.method == "GET" and SDK_PATH["health"].match(r.url.path) for r in health_reqs)},
        "not_checked": "live IoTO behaviour (server-side validation, ids, Kafka/Cassandra latency, non-idempotent "
                       "re-sends) - needs onboarding keys; tests/test_ioto.py emulates it with a port of the backend rules",
    })
    return out


def main() -> int:
    res: dict[str, Any] = {"task": "T5 interoperability smoke tests", "generated_at": now_iso(), "machine": machine_info(),
                           "versions": pkg_versions(["httpx", "fastapi", "openapi-spec-validator", "openapi-schema-validator",
                                                     "jsonschema", "nostradamus-ioto-sdk", "shapely"])}
    for key, fn in (("A_stac_live", stac_part), ("B_openapi", openapi_part), ("C_ioto_vs_sdk", ioto_part)):
        try:
            res[key] = fn()
        except Exception as exc:  # noqa: BLE001
            res[key] = {"error": f"{type(exc).__name__}: {exc}"[:800]}
    write_json(OUT, res)
    print(json.dumps(res, indent=1, default=str)[:9000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
