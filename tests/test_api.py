# SPDX-License-Identifier: Apache-2.0
"""Tests of the AgroDuet REST API (agroduet.api.main) with FastAPI's TestClient.

Offline: B1/B2 data providers are monkeypatched with synthetic data (helpers from test_engine),
the NOSTRADAMUS STAC client is replaced by fakes, SQLite lives in a temporary directory.
"""
from __future__ import annotations

import gzip
import json
import sys
import types
import uuid
import warnings
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

with warnings.catch_warnings():   # starlette>=1.0 warns about httpx-based TestClient at import time
    warnings.simplefilter("ignore")
    from fastapi.testclient import TestClient

from agroduet import config
from agroduet.api import main as api
from agroduet.engine import fusion, timeseries
from agroduet.models import DataSourceRef, EdgeAlert, EdgeEvent, FieldParcel, Observation, RiskCard, Site
from tests.test_engine import TODAY, drought, gstage, make_daily, make_hourly, risk

V1 = "/api/v1"


# ================================================================================================
# Fixtures
# ================================================================================================
@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.delenv("AGRODUET_EDGE_TOKEN", raising=False)
    monkeypatch.setenv("AGRODUET_EDGE_AUTH", "off")       # lab opt-out; fail-closed default tested below
    monkeypatch.delenv("AGRODUET_RATE_LIMIT_PER_MIN", raising=False)
    monkeypatch.delenv("AGRODUET_API_DOCS", raising=False)
    monkeypatch.setattr(fusion, "today", lambda *_a, **_k: TODAY)
    pwa = tmp_path / "pwa"
    pwa.mkdir()
    (pwa / "index.html").write_text("<!doctype html><title>AgroDuet PWA</title>", encoding="utf-8")
    app = api.create_app(db_path=tmp_path / "agroduet-test.db", pwa_dir=pwa)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with TestClient(app) as c:
            yield c


@pytest.fixture
def fake_data(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Synthetic B1/B2 providers: daily/hourly loaders + growth stage, drought and disease results."""
    calls: dict[str, Any] = {"daily": 0, "drought": 0}
    state: dict[str, Any] = {"zadoks": 37, "cdi": "normal", "risks": [("septoria_tritici", 0.9), ("brown_rust", 0.2)]}

    def load_daily(lat: float, lon: float, start: date, end: date):
        calls["daily"] += 1
        return make_daily(max(start, end - timedelta(days=90)), end)

    def load_hourly(lat: float, lon: float, start: date, end: date):
        return make_hourly(start, end)

    def compute_drought(field, on, daily_hist, daily_fc, ndvi, **kwargs):
        calls["drought"] += 1
        return fusion.DroughtResult(status=drought(state["cdi"], on=on),
                                    limitations=["limitation.reanalysis_not_insitu"])

    for var in ("AGRODUET_M4_TEMPLATE", "AGRODUET_M1_TEMPLATE", "AGRODUET_RISKCARD_EO"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(fusion, "load_daily", load_daily)
    monkeypatch.setattr(fusion, "load_hourly", load_hourly)
    monkeypatch.setattr(fusion, "compute_growth_stage", lambda field, on, daily: gstage(state["zadoks"], on))
    monkeypatch.setattr(fusion, "compute_drought", compute_drought)
    monkeypatch.setattr(fusion, "compute_disease_risks",
                        lambda field, on, hh, dh, hf: [risk(d, s, on=on) for d, s in state["risks"]])
    monkeypatch.setattr(fusion, "topsoil_moisture_percentile", lambda daily, on: None)
    monkeypatch.setattr(fusion, "load_ndvi", lambda field, on: None)
    monkeypatch.setattr(fusion, "weather_source", lambda data=None: fusion.WEATHER_SOURCE_FALLBACK)
    return {"calls": calls, "state": state}


def event(device: str, seq: int, ts: datetime, variable: str = "air_temperature", value: float = 5.0,
          unit: str = "degC") -> dict[str, Any]:
    return EdgeEvent(event_id=str(uuid.uuid4()), device_id=device, seq=seq, ts=ts, variable=variable, value=value,
                     unit=unit, lat=51.81, lon=11.70).model_dump(mode="json")


# ================================================================================================
# Meta endpoints
# ================================================================================================
def test_health(client: TestClient) -> None:
    r = client.get(f"{V1}/health")
    assert r.status_code == 200 and r.json() == {"status": "ok", "version": "0.1.0"}


def test_sites(client: TestClient) -> None:
    r = client.get(f"{V1}/sites")
    assert r.status_code == 200
    sites = [Site.model_validate(s) for s in r.json()]
    assert {s.id for s in sites} == set(config.SITES)


def test_fields_geojson(client: TestClient) -> None:
    r = client.get(f"{V1}/fields")
    assert r.status_code == 200
    fc = r.json()
    assert fc["type"] == "FeatureCollection" and len(fc["features"]) == len(config.FIELDS)
    for feat in fc["features"]:
        assert feat["type"] == "Feature" and feat["geometry"]["type"] == "Polygon"
        assert "geometry" not in feat["properties"]
        parcel = FieldParcel.model_validate(feat["properties"] | {"geometry": feat["geometry"]})
        assert parcel == config.FIELDS[parcel.id]


def test_datasources(client: TestClient) -> None:
    r = client.get(f"{V1}/datasources")
    assert r.status_code == 200
    refs = [DataSourceRef.model_validate(x) for x in r.json()]
    ids = {x.id for x in refs}
    assert {"open-meteo-era5", "nostradamus-m1-cdi", "nostradamus-m4-disease-risk", "nostradamus-ioto",
            "agroduet-rules", "agroduet-indicators", "agroduet-gdd", "agroduet-economics"} <= ids
    assert len(ids) == len(refs)


def test_openapi_lists_contract_paths(client: TestClient) -> None:
    spec = client.get("/openapi.json").json()
    assert spec["openapi"].startswith("3.")
    expected = {"/health", "/sites", "/fields", "/fields/{field_id}/riskcard", "/fields/{field_id}/timeseries",
                "/edge/events", "/edge/alerts", "/observations", "/datasources", "/eo/scenes"}
    assert {V1 + p for p in expected} <= set(spec["paths"])
    assert "post" in spec["paths"][f"{V1}/edge/events"] and "get" in spec["paths"][f"{V1}/edge/alerts"]
    assert client.get("/docs").status_code == 200


def test_i18n_endpoint(client: TestClient) -> None:
    r = client.get(f"{V1}/i18n/de")
    body = r.json()
    assert r.status_code == 200 and body["lang"] == "de"
    assert body["messages"]["disease.yellow_rust"] == "Gelbrost"
    assert client.get(f"{V1}/i18n/xx").json()["lang"] == "en"


def test_pwa_static_root_and_cors(client: TestClient) -> None:
    r = client.get("/")
    assert r.status_code == 200 and "AgroDuet PWA" in r.text
    pre = client.options(f"{V1}/health", headers={"Origin": "http://localhost:5173",
                                                  "Access-Control-Request-Method": "GET"})
    assert pre.headers.get("access-control-allow-origin") == "http://localhost:5173"
    other = client.get(f"{V1}/health", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in other.headers


def _vary(headers: Any) -> set[str]:
    return {v.strip().lower() for v in headers.get("vary", "").split(",") if v.strip()}


def test_cors_only_on_the_api_and_no_vary_origin_on_static_files(tmp_path: Path) -> None:
    """Regression D1: the CORS middleware added ``Vary: Origin`` to every response, also to the PWA's
    static files. Chrome sends ``Origin`` with module-script requests but not with the service worker's
    precache requests, so the worker's cache lookup missed the modules and the PWA could not start
    offline. CORS now applies to /api/ only; the static app shell carries no CORS headers and no Vary: Origin."""
    pwa = tmp_path / "pwa"
    for rel in ("index.html", "sw.js", "manifest.webmanifest", "src/app.js", "i18n/en.json", "icons/icon.svg"):
        f = pwa / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("<!doctype html><title>x</title>" if rel.endswith(".html") else "{}", encoding="utf-8")
    app = api.create_app(db_path=tmp_path / "cors.db", pwa_dir=pwa)
    origin = "http://127.0.0.1:8000"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with TestClient(app) as c:
            for path in ("/", "/index.html", "/sw.js", "/manifest.webmanifest", "/src/app.js", "/i18n/en.json",
                         "/icons/icon.svg"):
                for headers in ({"Origin": origin}, {}):
                    r = c.get(path, headers=headers)
                    assert r.status_code == 200, path
                    assert "origin" not in _vary(r.headers), (path, r.headers.get("vary"))
                    assert "access-control-allow-origin" not in r.headers, path
            r = c.get(f"{V1}/health", headers={"Origin": origin})
            assert r.headers.get("access-control-allow-origin") == origin and "origin" in _vary(r.headers)
            pre = c.options(f"{V1}/fields", headers={"Origin": origin, "Access-Control-Request-Method": "GET"})
            assert pre.status_code == 200 and pre.headers.get("access-control-allow-origin") == origin
            assert "access-control-allow-origin" not in c.get(f"{V1}/health", headers={"Origin": "https://x.example"}).headers


def test_static_app_shell_is_compressed_and_has_cache_control(tmp_path: Path) -> None:
    """Regression D7: the API served the app shell uncompressed and without Cache-Control. Text files are
    now gzip-compressed for clients that accept it (weak ETag, Vary: Accept-Encoding); index.html, sw.js,
    the manifest and the other unversioned files are revalidated on every use (no-cache), vendor/ and icons/
    are cached for one day; conditional requests still get 304."""
    import re

    pwa = config.ROOT_DIR / "pwa"
    shell = re.findall(r"'([^']+)'", re.search(r"const SHELL = \[(.*?)\];", (pwa / "sw.js").read_text(encoding="utf-8"),
                                                 re.S).group(1))
    app = api.create_app(db_path=tmp_path / "static.db", pwa_dir=pwa)
    gz = {"Accept-Encoding": "gzip, deflate, br"}
    raw_total = wire_total = 0
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with TestClient(app) as c:
            for rel in ["sw.js", *shell]:
                data = (pwa / rel).read_bytes()
                r = c.get("/" + rel, headers=gz)
                assert r.status_code == 200 and r.content == data, rel
                text = rel.rsplit(".", 1)[-1] in ("html", "js", "css", "json", "webmanifest", "svg")
                long_cache = rel.startswith(("vendor/", "icons/"))
                assert r.headers["cache-control"] == ("public, max-age=86400" if long_cache else "no-cache"), rel
                assert r.headers.get("etag"), rel
                if text:
                    assert r.headers.get("content-encoding") == "gzip", rel
                    assert r.headers["etag"].startswith('W/"') and "accept-encoding" in _vary(r.headers), rel
                    assert r.num_bytes_downloaded < len(data), rel
                else:                                             # PNG images are already compressed
                    assert "content-encoding" not in r.headers, rel
                raw_total += len(data)
                wire_total += r.num_bytes_downloaded
            assert wire_total < 0.6 * raw_total                   # the whole precache list incl. sw.js
            for path in ("/", "/index.html"):
                r = c.get(path, headers=gz)
                assert r.headers["cache-control"] == "no-cache" and r.headers["content-encoding"] == "gzip"
            # revalidation: the weak ETag of the compressed copy gives a 304 with the same caching headers
            first = c.get("/src/app.js", headers=gz)
            again = c.get("/src/app.js", headers={**gz, "If-None-Match": first.headers["etag"]})
            assert again.status_code == 304 and again.content == b""
            assert again.headers["etag"] == first.headers["etag"] and again.headers["cache-control"] == "no-cache"
            assert c.get("/sw.js", headers={**gz, "If-None-Match": c.get("/sw.js").headers["etag"]}).status_code == 304
            # a client without gzip gets the file as it is, with the strong ETag
            plain = c.get("/src/app.js", headers={"Accept-Encoding": "identity"})
            assert "content-encoding" not in plain.headers and not plain.headers["etag"].startswith("W/")
            assert plain.content == (pwa / "src" / "app.js").read_bytes() and plain.headers["cache-control"] == "no-cache"
            # mock data (re-wrapped by the service worker) and the API's JSON are not compressed by this change
            mock = c.get("/mock/index.json", headers=gz)
            assert "content-encoding" not in mock.headers and mock.headers["cache-control"] == "no-cache"
            assert "content-encoding" not in c.get(f"{V1}/sites", headers=gz).headers


def test_no_static_mount_without_pwa_folder(tmp_path: Path) -> None:
    app = api.create_app(db_path=tmp_path / "x.db", pwa_dir=tmp_path / "missing")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with TestClient(app) as c:
            assert c.get("/").status_code == 404
            assert c.get(f"{V1}/health").status_code == 200


def test_static_files_are_limited_to_the_app_shell(tmp_path: Path) -> None:
    """Regression (review 2026-11-30): the API served the whole pwa/ folder (tests, tools, dev server)."""
    pwa = tmp_path / "pwa"
    for rel in ("index.html", "sw.js", "src/app.js", "i18n/en.json", "mock/index.json", "dev_server.py",
                "README.md", "tools/make_icons.py", "tests/conftest.py"):
        f = pwa / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("<!doctype html><title>x</title>" if rel.endswith(".html") else "x", encoding="utf-8")
    app = api.create_app(db_path=tmp_path / "s.db", pwa_dir=pwa)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with TestClient(app) as c:
            for ok in ("/", "/index.html", "/sw.js", "/src/app.js", "/i18n/en.json", "/mock/index.json"):
                assert c.get(ok).status_code == 200, ok
            for hidden in ("/dev_server.py", "/README.md", "/tools/make_icons.py", "/tests/conftest.py",
                           "/src/../dev_server.py", "/%2e%2e/README.md"):
                assert c.get(hidden).status_code == 404, hidden


def test_security_headers_and_pinned_swagger_ui(client: TestClient, monkeypatch: pytest.MonkeyPatch,
                                                tmp_path: Path) -> None:
    for path in ("/", f"{V1}/health"):
        h = client.get(path).headers
        assert h["x-content-type-options"] == "nosniff"
        assert h["referrer-policy"] == "strict-origin-when-cross-origin"
        assert h["x-frame-options"] == "DENY" and "frame-ancestors 'none'" in h["content-security-policy"]
    docs = client.get("/docs")
    assert docs.status_code == 200
    assert f"swagger-ui-dist@{api.SWAGGER_UI_VERSION}/swagger-ui-bundle.js" in docs.text
    assert "swagger-ui-dist@5/" not in docs.text and docs.text.count('integrity="sha384-') == 2
    assert "fastapi.tiangolo.com" not in docs.text
    assert client.get("/redoc").status_code == 404
    assert client.get("/openapi.json").status_code == 200
    monkeypatch.setenv("AGRODUET_API_DOCS", "off")
    app = api.create_app(db_path=tmp_path / "d.db", pwa_dir=tmp_path / "none")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with TestClient(app) as c:
            assert c.get("/docs").status_code == 404 and c.get("/openapi.json").status_code == 200


def test_plain_request_body_over_16_mb_is_rejected(client: TestClient) -> None:
    """Regression (review 2026-11-30): only gzip bodies were limited by AgroDuet itself; the limit for
    plain bodies relied on FastAPI's max_body_size, which older FastAPI releases silently ignore."""
    big = b"[" + b" " * (api.MAX_BODY_BYTES + 10) + b"]"
    r = client.post(f"{V1}/edge/events", content=big, headers={"Content-Type": "application/json"})
    assert r.status_code == 413
    ok = client.post(f"{V1}/edge/events", content=b"[]", headers={"Content-Type": "application/json"})
    assert ok.status_code == 200 and ok.json() == {"accepted": 0, "duplicates": 0}


def test_protected_endpoints_fail_closed_without_token(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression (review 2026-11-30): without AGRODUET_EDGE_TOKEN the edge uploads and the observation
    listing (GPS positions, free text) were open to anyone. They are now closed unless the lab opt-out
    AGRODUET_EDGE_AUTH=off is set; the PWA's POST /observations stays open but bounded and rate-limited."""
    monkeypatch.delenv("AGRODUET_EDGE_AUTH", raising=False)
    ev = [event("node-closed", 1, datetime(2026, 4, 3, tzinfo=timezone.utc))]
    alert = EdgeAlert(alert_id="c-1", device_id="node-closed", ts=datetime(2026, 4, 3, tzinfo=timezone.utc),
                      kind="frost", level="moderate", message_key="alert.frost").model_dump(mode="json")
    assert client.post(f"{V1}/edge/events", json=ev).status_code == 403
    assert client.post(f"{V1}/edge/alerts", json=[alert]).status_code == 403
    assert client.get(f"{V1}/observations").status_code == 403
    obs = Observation(client_id="c-obs-1", field_id="dlg-ww-01", observed_at=datetime(2026, 4, 3, tzinfo=timezone.utc),
                      kind="note", note="ok").model_dump(mode="json")
    assert client.post(f"{V1}/observations", json=obs).status_code == 200
    monkeypatch.setenv("AGRODUET_EDGE_TOKEN", "test-token-not-a-secret")
    auth = {"Authorization": "Bearer test-token-not-a-secret"}
    assert client.get(f"{V1}/observations").status_code == 401
    assert client.get(f"{V1}/observations", headers=auth).status_code == 200
    assert client.post(f"{V1}/edge/events", json=ev, headers=auth).status_code == 200


def test_rate_limit_on_observations_and_eo(client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AGRODUET_RATE_LIMIT_PER_MIN", "3")
    app = api.create_app(db_path=tmp_path / "rl.db", pwa_dir=tmp_path / "none")
    monkeypatch.setattr(api, "make_stac_client", lambda country: FakeStac([]))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with TestClient(app) as c:
            codes = []
            for i in range(4):
                obs = Observation(client_id=f"rl-{i}", field_id="dlg-ww-01", kind="note",
                                  observed_at=datetime(2026, 4, 3, tzinfo=timezone.utc)).model_dump(mode="json")
                codes.append(c.post(f"{V1}/observations", json=obs).status_code)
            assert codes == [200, 200, 200, 429]
            eo = [c.get(f"{V1}/eo/scenes", params={"field_id": "dlg-ww-01", "start": f"2024-0{m}-01",
                                                    "end": f"2024-0{m}-10"}).status_code for m in range(1, 5)]
            assert eo == [200, 200, 200, 429]
            assert "retry-after" in c.get(f"{V1}/eo/scenes", params={"field_id": "dlg-ww-01"}).headers


def test_eo_scene_queries_are_rounded_to_whole_months(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Arbitrary date ranges map to month-aligned upstream queries (bounded STAC requests and cache
    files); the answer still contains only the scenes of the requested range."""
    scenes = [{"id": f"s-{d}", "date": d} for d in ("2024-05-02", "2024-05-15", "2024-06-03", "2024-06-29")]
    fake = FakeStac(scenes)
    monkeypatch.setattr(api, "make_stac_client", lambda country: fake)
    r = client.get(f"{V1}/eo/scenes", params={"field_id": "dlg-ww-01", "start": "2024-05-10", "end": "2024-06-20"})
    assert [x["id"] for x in r.json()] == ["s-2024-05-15", "s-2024-06-03"]
    assert fake.calls == [("Polygon", date(2024, 5, 1), date(2024, 6, 30), "s2_l2a", None)]
    r2 = client.get(f"{V1}/eo/scenes", params={"field_id": "dlg-ww-01", "start": "2024-05-11", "end": "2024-06-21"})
    assert [x["id"] for x in r2.json()] == ["s-2024-05-15", "s-2024-06-03"]
    assert len(fake.calls) == 1, "same month range: served from the cache, no new upstream query"


@pytest.mark.parametrize("path,payload", [
    ("/edge/events", [{"event_id": "a", "device_id": "d", "seq": 1, "ts": "0001-01-01T00:00:00+05:00",
                       "variable": "air_temperature", "value": 1.0, "unit": "degC"}]),
    ("/edge/events", [{"event_id": "a", "device_id": "d", "seq": 2**70, "ts": "2026-04-01T00:00:00Z",
                       "variable": "air_temperature", "value": 1.0, "unit": "degC"}]),
    ("/edge/events", [{"event_id": "a", "device_id": "d", "seq": 1, "ts": "2026-04-01T00:00:00Z",
                       "variable": "air_temperature", "value": 1.0, "unit": "degC", "lat": 999.0, "lon": -999.0}]),
    ("/edge/events", [{"event_id": "", "device_id": "d", "seq": 1, "ts": "2026-04-01T00:00:00Z",
                       "variable": "air_temperature", "value": 1.0, "unit": "degC"}]),
    ("/edge/events", [{"event_id": "a", "device_id": "d" * 1_000_000, "seq": 1, "ts": "2026-04-01T00:00:00Z",
                       "variable": "air_temperature", "value": 1.0, "unit": "degC"}]),
    ("/observations", {"client_id": "o", "field_id": "dlg-ww-01", "observed_at": "9999-12-31T23:59:59-05:00",
                       "kind": "note"}),
    ("/observations", {"client_id": "o", "field_id": "dlg-ww-01", "observed_at": "2026-04-01T00:00:00Z",
                       "kind": "growth_stage", "zadoks": -50, "lat": 1000.0}),
    ("/observations", {"client_id": "o", "field_id": "dlg-ww-01", "observed_at": "2026-04-01T00:00:00Z",
                       "kind": "note", "note": "x" * 1_000_001}),
])
def test_out_of_range_input_is_422_not_500(client: TestClient, path: str, payload: Any) -> None:
    """Regression (review 2026-11-30): unbounded input models caused HTTP 500s (timestamp / integer
    overflows) or stored absurd values. They are rejected with HTTP 422 now."""
    r = client.post(V1 + path, json=payload)
    assert r.status_code == 422, r.text[:200]


@pytest.mark.parametrize("bad", ["NaN", "Infinity"])
def test_non_finite_values_are_rejected_not_counted_as_duplicates(client: TestClient, bad: str) -> None:
    """A NaN reading used to be stored as NULL, swallowed by INSERT OR IGNORE and reported as a
    DUPLICATE, so the edge node deleted it from its buffer (silent data loss). Now: HTTP 422."""
    body = ('[{"event_id": "nan-1", "device_id": "d", "seq": 1, "ts": "2026-04-01T00:00:00Z", '
            '"variable": "air_temperature", "value": %s, "unit": "degC"}]' % bad)
    r = client.post(f"{V1}/edge/events", content=body.encode(), headers={"Content-Type": "application/json"})
    assert r.status_code == 422
    assert api.Store(client.app.state.db_path).count_events("d") == 0
    assert client.get(f"{V1}/edge/alerts", params={"since": "0001-01-01T00:00:00+05:00"}).status_code == 422


# ================================================================================================
# Risk card and time series
# ================================================================================================
def test_riskcard_replay_schema_and_cache(client: TestClient, fake_data: dict[str, Any]) -> None:
    r = client.get(f"{V1}/fields/dlg-ww-01/riskcard", params={"date": "2024-05-20", "lang": "de"})
    assert r.status_code == 200, r.text
    card = RiskCard.model_validate(r.json())
    assert card.field_id == "dlg-ww-01" and card.date == date(2024, 5, 20) and card.mode == "replay"
    top = card.recommendations[0]
    assert top.kind == "fungicide" and top.explanation.text.startswith("Eine Fungizidbehandlung lohnt sich")
    assert "limit.replay_perfect_forecast" in top.explanation.limitations
    calls = dict(fake_data["calls"])
    again = client.get(f"{V1}/fields/dlg-ww-01/riskcard", params={"date": "2024-05-20", "lang": "de"})
    assert again.status_code == 200 and again.json() == r.json()
    assert fake_data["calls"] == calls, "second request must be served from the cache"
    en = client.get(f"{V1}/fields/dlg-ww-01/riskcard", params={"date": "2024-05-20", "lang": "en-GB"})
    assert en.json()["recommendations"][0]["explanation"]["text"].startswith("Fungicide application pays off")


def test_riskcard_defaults_to_today_live(client: TestClient, fake_data: dict[str, Any],
                                         monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fusion, "load_forecast_daily",
                        lambda lat, lon, days: make_daily(TODAY, TODAY + timedelta(days=days - 1)))
    monkeypatch.setattr(fusion, "load_forecast_hourly",
                        lambda lat, lon, days: make_hourly(TODAY, TODAY + timedelta(days=days - 1)))
    r = client.get(f"{V1}/fields/dlg-wb-01/riskcard")
    assert r.status_code == 200, r.text
    card = RiskCard.model_validate(r.json())
    assert card.mode == "live" and card.date == TODAY


def test_today_is_the_local_date_of_the_field_site(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression (review 2026-11-30): "today" is the site's local standard-time date (B1 weather
    contract: UTC+1 at DLG, UTC+2 in Cyprus), not the server's date (UTC in the container)."""
    monkeypatch.setattr(fusion, "_utc_now", lambda: datetime(2026, 6, 15, 23, 30, tzinfo=timezone.utc))
    assert fusion.today(config.FIELDS["dlg-ww-01"]) == date(2026, 6, 16)    # 00:30 UTC+1
    assert fusion.today(config.FIELDS["ach-wb-01"]) == date(2026, 6, 16)    # 01:30 UTC+2
    monkeypatch.setattr(fusion, "_utc_now", lambda: datetime(2026, 6, 15, 22, 30, tzinfo=timezone.utc))
    assert fusion.today(config.FIELDS["dlg-ww-01"]) == date(2026, 6, 15)    # 23:30 UTC+1
    assert fusion.today(config.FIELDS["ach-wb-01"]) == date(2026, 6, 16)    # 00:30 UTC+2


def test_riskcard_accepts_the_sites_local_today_at_night(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                         fake_data: dict[str, Any]) -> None:
    """At 23:30 UTC the local date at both sites is already the next day: the live card for that
    date must not be rejected as "in the future" (it was HTTP 422 before the fix)."""
    monkeypatch.delenv("AGRODUET_EDGE_TOKEN", raising=False)
    monkeypatch.setattr(fusion, "_utc_now", lambda: datetime(2026, 6, 15, 23, 30, tzinfo=timezone.utc))
    local = date(2026, 6, 16)
    monkeypatch.setattr(fusion, "load_forecast_daily",
                        lambda lat, lon, days: make_daily(local, local + timedelta(days=days - 1)))
    monkeypatch.setattr(fusion, "load_forecast_hourly",
                        lambda lat, lon, days: make_hourly(local, local + timedelta(days=days - 1)))
    app = api.create_app(db_path=tmp_path / "tz.db", pwa_dir=tmp_path / "no-pwa")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with TestClient(app) as c:
            for fid in ("dlg-ww-01", "ach-wb-01"):
                r = c.get(f"{V1}/fields/{fid}/riskcard", params={"date": local.isoformat()})
                assert r.status_code == 200, (fid, r.text)
                assert r.json()["mode"] == "live" and r.json()["date"] == local.isoformat()
                default = c.get(f"{V1}/fields/{fid}/riskcard")              # no date = the site's today
                assert default.status_code == 200 and default.json()["date"] == local.isoformat()
            future = c.get(f"{V1}/fields/dlg-ww-01/riskcard", params={"date": "2026-06-17"})
            assert future.status_code == 422


def test_riskcard_economic_overrides(client: TestClient, fake_data: dict[str, Any]) -> None:
    base = client.get(f"{V1}/fields/dlg-ww-01/riskcard", params={"date": "2024-05-20"}).json()
    dear = client.get(f"{V1}/fields/dlg-ww-01/riskcard",
                      params={"date": "2024-05-20", "price_eur_t": 300, "treatment_cost_eur_ha": 40,
                              "efficacy": 0.8}).json()
    e0, e1 = base["recommendations"][0]["economic"], dear["recommendations"][0]["economic"]
    assert e1["price_eur_t"] == 300 and e1["treatment_cost_eur_ha"] == 40
    assert e1["net_benefit_eur_ha"] > e0["net_benefit_eur_ha"]
    assert not any(k.startswith("limit.economics_default")
                   for k in dear["recommendations"][0]["explanation"]["limitations"])
    # price and cost only (what the PWA settings offer): only the efficacy is named as a default
    pc = client.get(f"{V1}/fields/dlg-ww-01/riskcard",
                    params={"date": "2024-05-20", "price_eur_t": 300, "treatment_cost_eur_ha": 40}).json()
    lims = pc["recommendations"][0]["explanation"]["limitations"]
    assert "limit.economics_default_efficacy" in lims and "limit.economics_defaults" not in lims


def test_riskcard_irrigation_on_irrigated_plot(client: TestClient, fake_data: dict[str, Any],
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    fake_data["state"].update(zadoks=45, risks=[])

    def dry(field, on, daily_hist, daily_fc, ndvi, **kwargs):
        return fusion.DroughtResult(status=drought("warning", on=on, deficit=120.0),
                                    details={"water_balance": {"taw_mm": 200.0, "raw_mm": 110.0}})

    monkeypatch.setattr(fusion, "compute_drought", dry)
    monkeypatch.setattr(fusion, "load_daily",
                        lambda lat, lon, s, e: make_daily(max(s, e - timedelta(days=90)), e, precip=0.0))
    r = client.get(f"{V1}/fields/dlg-ww-02-irr/riskcard", params={"date": "2024-05-20"})
    assert r.status_code == 200, r.text
    irr = [x for x in r.json()["recommendations"] if x["kind"] == "irrigation"]
    # need 120 - 0.2 * 200 = 80 mm; one application is capped at 30 mm (heuristic)
    assert len(irr) == 1 and irr[0]["amount"] == 30.0 and irr[0]["priority"] == 1
    assert irr[0]["explanation"]["params"]["total"] == 80.0


@pytest.mark.parametrize("path,params,status", [
    ("/fields/nope/riskcard", {}, 404),
    ("/fields/dlg-ww-01/riskcard", {"date": "2030-01-01"}, 422),
    ("/fields/dlg-ww-01/riskcard", {"date": "31.05.2024"}, 422),
    ("/fields/dlg-ww-01/riskcard", {"date": "2024-05-20", "price_eur_t": -5}, 422),
    ("/fields/dlg-ww-01/timeseries", {"start": "2024-06-01", "end": "2024-05-01"}, 422),
    ("/fields/dlg-ww-01/timeseries", {"start": "2020-01-01", "end": "2024-05-01"}, 422),
    ("/fields/nope/timeseries", {}, 404),
    ("/eo/scenes", {"field_id": "nope"}, 404),
])
def test_input_validation(client: TestClient, path: str, params: dict[str, Any], status: int) -> None:
    assert client.get(V1 + path, params=params).status_code == status


def _assert_matches_openapi(spec: dict[str, Any], method: str, template: str, resp: Any) -> None:
    """The response status is declared for the operation and the body is valid against its declared schema."""
    from openapi_schema_validator import OAS31Validator

    declared = spec["paths"][template][method]["responses"]
    code = str(resp.status_code)
    assert code in declared, f"{method.upper()} {template}: HTTP {code} not declared (declared: {sorted(declared)})"
    schema = declared[code]["content"]["application/json"]["schema"]
    errors = list(OAS31Validator({**schema, "components": spec["components"]}).iter_errors(resp.json()))
    assert not errors, f"{method.upper()} {template} HTTP {code}: {errors[0].message} - body {resp.text[:200]}"


def test_error_responses_match_the_openapi_document(client: TestClient, monkeypatch: pytest.MonkeyPatch,
                                                    tmp_path: Path) -> None:
    """Regression D2: the 404 for an unknown field was not declared in /openapi.json, and the 422 for a
    future date returned ``{"detail": "<string>"}`` although the document declares FastAPI's
    validation-error array. Every error status the API returns is now declared with its real body, and
    all HTTP 422 bodies have the declared shape."""
    pytest.importorskip("openapi_schema_validator")
    spec = client.get("/openapi.json").json()
    rc, ts, obs = f"{V1}/fields/{{field_id}}/riskcard", f"{V1}/fields/{{field_id}}/timeseries", f"{V1}/observations"
    observation = Observation(client_id="d2-obs", field_id="dlg-ww-01", kind="note",
                              observed_at=datetime(2026, 4, 3, tzinfo=timezone.utc)).model_dump(mode="json")
    calls: list[tuple[str, str, str, dict[str, Any], int]] = [
        ("get", "/fields/no-such-field/riskcard?date=2024-05-20", rc, {}, 404),
        ("get", "/fields/dlg-ww-01/riskcard?date=2099-01-01", rc, {}, 422),
        ("get", "/fields/dlg-ww-01/riskcard?date=not-a-date", rc, {}, 422),
        ("get", "/fields/no-such-field/timeseries", ts, {}, 404),
        ("get", "/fields/dlg-ww-01/timeseries?start=2024-06-01&end=2024-05-01", ts, {}, 422),
        ("get", "/fields/dlg-ww-01/timeseries?start=2020-01-01&end=2024-05-01", ts, {}, 422),
        ("get", "/edge/alerts?since=1800-01-01T00:00:00Z", f"{V1}/edge/alerts", {}, 422),
        ("post", "/observations", obs, {"json": dict(observation, field_id="no-such-field")}, 404),
        ("post", "/observations", obs, {"json": dict(observation, severity=9)}, 422),
        ("get", "/eo/scenes?field_id=no-such-field", f"{V1}/eo/scenes", {}, 404),
        ("get", "/eo/scenes?field_id=dlg-ww-01&start=2024-06-01&end=2024-05-01", f"{V1}/eo/scenes", {}, 422),
        ("post", "/edge/events", f"{V1}/edge/events",
         {"content": b"not gzip", "headers": {"Content-Type": "application/json", "Content-Encoding": "gzip"}}, 400),
        ("post", "/edge/events", f"{V1}/edge/events",
         {"content": b"[" + b" " * (api.MAX_BODY_BYTES + 10) + b"]", "headers": {"Content-Type": "application/json"}},
         413),
    ]
    for method, url, template, kwargs, status in calls:
        r = client.request(method.upper(), V1 + url, **kwargs)
        assert r.status_code == status, (url, r.status_code, r.text[:200])
        _assert_matches_openapi(spec, method, template, r)
    future = client.get(f"{V1}/fields/dlg-ww-01/riskcard", params={"date": "2099-01-01"}).json()
    assert future["detail"][0]["loc"] == ["query", "date"] and "in the future" in future["detail"][0]["msg"]

    # 503: weather history not available / Data Cube offline
    def offline(*args: Any, **kwargs: Any) -> Any:
        raise OSError("offline and not cached")

    monkeypatch.setattr(fusion, "load_daily", offline)
    r = client.get(f"{V1}/fields/dlg-ww-01/riskcard", params={"date": "2024-05-21"})
    assert r.status_code == 503
    _assert_matches_openapi(spec, "get", rc, r)

    class StacOfflineError(RuntimeError):
        pass

    monkeypatch.setattr(api, "make_stac_client", lambda country: FakeStac(error=StacOfflineError("not cached")))
    r = client.get(f"{V1}/eo/scenes", params={"field_id": "dlg-ww-01", "start": "2023-01-01", "end": "2023-02-01"})
    assert r.status_code == 503
    _assert_matches_openapi(spec, "get", f"{V1}/eo/scenes", r)

    # 401 / 403 of the token-protected endpoints and 429 of the rate limit
    monkeypatch.delenv("AGRODUET_EDGE_AUTH", raising=False)
    r = client.get(f"{V1}/observations")
    assert r.status_code == 403
    _assert_matches_openapi(spec, "get", obs, r)
    monkeypatch.setenv("AGRODUET_EDGE_TOKEN", "test-token-not-a-secret")
    r = client.post(f"{V1}/edge/events", json=[])
    assert r.status_code == 401
    _assert_matches_openapi(spec, "post", f"{V1}/edge/events", r)
    monkeypatch.setenv("AGRODUET_RATE_LIMIT_PER_MIN", "1")
    limited = api.create_app(db_path=tmp_path / "rl.db", pwa_dir=tmp_path / "none")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with TestClient(limited) as c:
            assert c.post(f"{V1}/observations", json=observation).status_code == 200
            r = c.post(f"{V1}/observations", json=dict(observation, client_id="d2-obs-2"))
            assert r.status_code == 429
            _assert_matches_openapi(spec, "post", obs, r)


def test_riskcard_data_unavailable_is_503(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def offline(*args: Any, **kwargs: Any) -> Any:
        raise OSError("offline and not cached")

    monkeypatch.setattr(fusion, "load_daily", offline)
    r = client.get(f"{V1}/fields/dlg-ww-01/riskcard", params={"date": "2024-05-20"})
    assert r.status_code == 503 and "data unavailable" in r.json()["detail"]


def test_timeseries(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_series(field, start, end, **kwargs):
        seen.update(field=field.id, start=start, end=end)
        days = [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]
        return {"field_id": field.id, "dates": days, "spi_3": [0.1] * len(days),
                "soil_moisture_percentile": [50.0] * len(days), "zadoks": [31] * len(days),
                "disease": {"septoria_tritici": [0.2] * len(days)}, "precip": [0.0] * len(days), "unavailable": []}

    monkeypatch.setattr(timeseries, "field_timeseries", fake_series)
    r = client.get(f"{V1}/fields/dlg-ww-01/timeseries", params={"start": "2024-04-01", "end": "2024-04-10"})
    assert r.status_code == 200
    body = r.json()
    assert {"dates", "spi_3", "soil_moisture_percentile", "zadoks", "disease"} <= set(body)
    assert len(body["dates"]) == 10 and body["disease"]["septoria_tritici"][0] == 0.2
    assert seen == {"field": "dlg-ww-01", "start": date(2024, 4, 1), "end": date(2024, 4, 10)}
    default = client.get(f"{V1}/fields/dlg-ww-01/timeseries")
    assert default.status_code == 200 and seen["end"] == TODAY and seen["start"] == TODAY - timedelta(days=120)


# ================================================================================================
# Edge events, alerts, observations (SQLite, idempotency)
# ================================================================================================
def test_edge_events_idempotent(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    t0 = datetime(2026, 4, 1, 6, 0, tzinfo=timezone.utc)
    batch = [event("node-1", i, t0 + timedelta(minutes=15 * i)) for i in range(5)]
    r1 = client.post(f"{V1}/edge/events", json=batch)
    assert r1.status_code == 200 and r1.json() == {"accepted": 5, "duplicates": 0}
    r2 = client.post(f"{V1}/edge/events", json=batch)                     # replay after an outage
    assert r2.json() == {"accepted": 0, "duplicates": 5}
    mixed = batch[:2] + [event("node-1", 9, t0 + timedelta(hours=3))] + [batch[0]]
    r3 = client.post(f"{V1}/edge/events", json=mixed)
    assert r3.json() == {"accepted": 1, "duplicates": 3}                    # accepted + duplicates == len(batch)
    store = api.Store(client.app.state.db_path)
    assert store.count_events("node-1") == 6
    bad = client.post(f"{V1}/edge/events", json=[{"event_id": "x", "device_id": "n", "seq": 1}])
    assert bad.status_code == 422


def test_edge_events_gzip_body(client: TestClient) -> None:
    t0 = datetime(2026, 4, 2, 6, 0, tzinfo=timezone.utc)
    body = gzip.compress(json.dumps([event("node-gz", i, t0 + timedelta(minutes=i)) for i in range(3)]).encode())
    r = client.post(f"{V1}/edge/events", content=body,
                    headers={"Content-Type": "application/json", "Content-Encoding": "gzip"})
    assert r.status_code == 200 and r.json() == {"accepted": 3, "duplicates": 0}
    broken = client.post(f"{V1}/edge/events", content=b"not gzip",
                         headers={"Content-Type": "application/json", "Content-Encoding": "gzip"})
    assert broken.status_code == 400


def test_edge_token_required_when_configured(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGRODUET_EDGE_TOKEN", "test-token-not-a-secret")
    payload = [event("node-auth", 1, datetime(2026, 4, 3, tzinfo=timezone.utc))]
    assert client.post(f"{V1}/edge/events", json=payload).status_code == 401
    wrong = client.post(f"{V1}/edge/events", json=payload, headers={"Authorization": "Bearer nope"})
    assert wrong.status_code == 401
    ok = client.post(f"{V1}/edge/events", json=payload, headers={"Authorization": "Bearer test-token-not-a-secret"})
    assert ok.status_code == 200 and ok.json()["accepted"] == 1


def test_cloud_alert_evaluation_plumbing(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Newly stored events are passed to the edge rule engine; alerts are stored once, as cloud alerts."""
    received: list[list[EdgeEvent]] = []

    def fake_evaluate(events: list[EdgeEvent], device_id: str | None = None, **kwargs: Any) -> list[EdgeAlert]:
        received.append(list(events))
        cold = [e for e in events if e.variable == "air_temperature" and e.value <= 0.0]
        if not cold:
            return []
        return [EdgeAlert(alert_id=f"frost-{device_id}-{cold[0].ts:%Y%m%d}", device_id=device_id, ts=cold[0].ts,
                          kind="frost", level="moderate", message_key="alert.frost")]

    module = types.ModuleType("agroduet.edge.rules")
    module.evaluate_events = fake_evaluate  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "agroduet.edge.rules", module)
    t0 = datetime(2026, 4, 5, 2, 0, tzinfo=timezone.utc)
    first = [event("node-2", i, t0 + timedelta(minutes=15 * i), value=1.0 - i) for i in range(4)]
    assert client.post(f"{V1}/edge/events", json=first).json()["accepted"] == 4
    assert len(received[-1]) == 4
    later = [event("node-2", 10, t0 + timedelta(hours=2), value=-3.0)]
    client.post(f"{V1}/edge/events", json=later)
    assert len(received[-1]) == 5, "window includes the stored events of the previous 48 h"
    alerts = [EdgeAlert.model_validate(a) for a in client.get(f"{V1}/edge/alerts", params={"device_id": "node-2"}).json()]
    assert len(alerts) == 1 and alerts[0].kind == "frost" and alerts[0].triggered_locally is False
    # the edge node later reports the same alert -> no duplicate, flag upgraded to "triggered locally"
    reported = alerts[0].model_copy(update={"triggered_locally": True}).model_dump(mode="json")
    assert client.post(f"{V1}/edge/alerts", json=[reported]).json() == {"accepted": 0, "duplicates": 1}
    again = client.get(f"{V1}/edge/alerts", params={"device_id": "node-2"}).json()
    assert len(again) == 1 and again[0]["triggered_locally"] is True


def test_cloud_alerts_with_real_edge_rules(client: TestClient) -> None:
    pytest.importorskip("agroduet.edge.rules")
    t0 = datetime(2026, 4, 6, 1, 0, tzinfo=timezone.utc)
    temps = [2.0, 0.5, -0.5, -1.5, -2.5, -3.0, -1.0, 1.0]
    batch = [event("node-frost", i, t0 + timedelta(minutes=15 * i), value=v) for i, v in enumerate(temps)]
    assert client.post(f"{V1}/edge/events", json=batch).json()["accepted"] == len(batch)
    alerts = client.get(f"{V1}/edge/alerts", params={"device_id": "node-frost"}).json()
    kinds = {(a["kind"], a["level"]) for a in alerts}
    assert ("frost", "moderate") in kinds or ("frost", "high") in kinds
    assert all(a["triggered_locally"] is False for a in alerts)
    n = len(alerts)
    client.post(f"{V1}/edge/events", json=batch)          # duplicate upload must not create new alerts
    assert len(client.get(f"{V1}/edge/alerts", params={"device_id": "node-frost"}).json()) == n


def test_cloud_alerts_continue_episodes_across_batches(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Uploads in many small batches give exactly the alerts of one pass of the device's rule engine over
    the whole stream (= the alerts the edge node raises locally, deterministic ids), and the crop of the
    nearest demo field filters the infection rules (no barley net blotch on a wheat station)."""
    rules = pytest.importorskip("agroduet.edge.rules")
    monkeypatch.delenv("AGRODUET_EDGE_DEVICE_CROPS", raising=False)
    lat, lon = fusion.field_centroid(config.FIELDS["dlg-ww-01"])
    assert api.edge_device_crop("node-wheat", [EdgeEvent(event_id="x", device_id="node-wheat", seq=1,
                                ts=datetime(2026, 5, 1, tzinfo=timezone.utc), variable="air_temperature",
                                value=1.0, unit="degC", lat=lat, lon=lon)]) == "winter_wheat"
    t0 = datetime(2026, 5, 10, 0, 0, tzinfo=timezone.utc)
    stream: list[EdgeEvent] = []
    for i in range(4 * 60):  # 60 h (> the 48 h window of the old re-evaluation): mild, wet, dry topsoil
        ts = t0 + timedelta(minutes=15 * i)
        for var, val, unit in (("air_temperature", 12.0, "degC"), ("relative_humidity", 97.0, "%"),
                               ("precipitation", 0.2, "mm"), ("leaf_wetness", 1.0, "1"),
                               ("soil_moisture_10cm", 0.15, "m3/m3")):
            stream.append(EdgeEvent(event_id=str(uuid.uuid4()), device_id="node-wheat", seq=len(stream) + 1, ts=ts,
                                    variable=var, value=val, unit=unit, lat=lat, lon=lon))
    engine = rules.RuleEngine("node-wheat", crop="winter_wheat")
    expected = {a.alert_id: a for ev in stream for a in engine.update(ev)}
    assert {a.kind for a in expected.values()} >= {"soil_moisture_critical", "infection_conditions"}
    for k in range(0, len(stream), 20):  # one hour of readings per upload, like frequent small syncs
        batch = [e.model_dump(mode="json") for e in stream[k:k + 20]]
        assert client.post(f"{V1}/edge/events", json=batch).json()["accepted"] == len(batch)
    got = client.get(f"{V1}/edge/alerts", params={"device_id": "node-wheat", "limit": 5000}).json()
    assert {a["alert_id"] for a in got} == set(expected)
    assert not any(a["target"] == "net_blotch" for a in got)
    assert all(a["triggered_locally"] is False for a in got)


def _wet_wheat_stream(device: str, slots: int, late_slot: int | None = None) -> list[EdgeEvent]:
    """15-min readings at 15 degC / 95 % RH near dlg-ww-01, numbered (seq) in INGEST order; with
    ``late_slot`` the humidity reading of that slot is ingested only after the next slot started."""
    lat, lon = fusion.field_centroid(config.FIELDS["dlg-ww-01"])
    t0 = datetime(2026, 5, 12, 0, 0, tzinfo=timezone.utc)
    order: list[tuple[datetime, str, float, str]] = []
    held: tuple[datetime, str, float, str] | None = None
    for i in range(slots):
        ts = t0 + timedelta(minutes=15 * i)
        order.append((ts, "air_temperature", 15.0, "degC"))
        if held is not None:
            order.append(held)
            held = None
        reading = (ts, "relative_humidity", 95.0, "%")
        if i == late_slot:
            held = reading
        else:
            order.append(reading)
    return [EdgeEvent(event_id=str(uuid.uuid4()), device_id=device, seq=k + 1, ts=ts, variable=var, value=val,
                      unit=unit, lat=lat, lon=lon) for k, (ts, var, val, unit) in enumerate(order)]


def test_cloud_alerts_treat_a_late_reading_like_the_edge(client: TestClient) -> None:
    """Regression (review 2026-11-30): a reading that reaches the edge node after its 15-min slot was
    closed is skipped there (``late_readings``); the cloud re-sorted by (ts, seq) and evaluated it,
    so edge and cloud raised different alerts. Both tiers now follow the ingest order (seq)."""
    rules = pytest.importorskip("agroduet.edge.rules")
    stream = _wet_wheat_stream("node-late", 32, late_slot=10)
    engine = rules.RuleEngine("node-late", crop="winter_wheat")
    edge = {a.alert_id for ev in stream for a in engine.update(ev)}
    assert engine.late_readings == 1 and edge
    assert {a.alert_id for a in rules.evaluate_events(sorted(stream, key=lambda e: e.ts), crop="winter_wheat")} \
        >= edge                                       # input order of the list does not matter, seq does
    for k in range(0, len(stream), 16):
        batch = [e.model_dump(mode="json") for e in stream[k:k + 16]]
        assert client.post(f"{V1}/edge/events", json=batch).status_code == 200
    cloud = {a["alert_id"] for a in client.get(f"{V1}/edge/alerts", params={"device_id": "node-late"}).json()}
    assert cloud == edge


def test_cloud_alert_evaluation_is_repeated_after_a_failure(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression (review 2026-11-30): when the cloud evaluation of an upload failed (e.g. a locked
    database) the events stayed stored but were never evaluated, because the edge node's retry is
    answered with duplicates only. The per-device watermark makes the next upload - even a
    duplicate-only one - evaluate them, without duplicating alerts."""
    import sqlite3

    rules = pytest.importorskip("agroduet.edge.rules")
    stream = _wet_wheat_stream("node-retry", 48)
    engine = rules.RuleEngine("node-retry", crop="winter_wheat")
    edge = {a.alert_id for ev in stream for a in engine.update(ev)}
    first, second = stream[:40], stream[40:]
    assert client.post(f"{V1}/edge/events", json=[e.model_dump(mode="json") for e in first]).status_code == 200

    original = api.Store.commit_rule_evaluation
    calls = {"n": 0}

    def flaky(self: Any, *args: Any, **kwargs: Any) -> int:
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("database is locked")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(api.Store, "commit_rule_evaluation", flaky)
    payload = [e.model_dump(mode="json") for e in second]
    r = client.post(f"{V1}/edge/events", json=payload)
    assert r.status_code == 200 and r.json() == {"accepted": len(second), "duplicates": 0}
    before = {a["alert_id"] for a in client.get(f"{V1}/edge/alerts", params={"device_id": "node-retry"}).json()}
    assert before < edge                              # the failed evaluation left a gap ...
    retry = client.post(f"{V1}/edge/events", json=payload)          # ... the edge node's retry: duplicates only
    assert retry.json() == {"accepted": 0, "duplicates": len(second)}
    after = client.get(f"{V1}/edge/alerts", params={"device_id": "node-retry"}).json()
    assert {a["alert_id"] for a in after} == edge and len(after) == len(edge)


def test_edge_alerts_upload_and_filter(client: TestClient) -> None:
    ts = datetime(2026, 4, 7, 5, 0, tzinfo=timezone.utc)
    a1 = EdgeAlert(alert_id="a-1", device_id="node-3", ts=ts, kind="infection_conditions",
                   target="septoria_tritici", level="high", message_key="alert.infection_conditions")
    a2 = EdgeAlert(alert_id="a-2", device_id="node-4", ts=ts + timedelta(hours=1), kind="frost", level="moderate",
                   message_key="alert.frost")
    payload = [a.model_dump(mode="json") for a in (a1, a2)]
    assert client.post(f"{V1}/edge/alerts", json=payload).json() == {"accepted": 2, "duplicates": 0}
    assert client.post(f"{V1}/edge/alerts", json=payload).json() == {"accepted": 0, "duplicates": 2}
    only3 = client.get(f"{V1}/edge/alerts", params={"device_id": "node-3"}).json()
    assert [a["alert_id"] for a in only3] == ["a-1"] and only3[0]["target"] == "septoria_tritici"
    everything = client.get(f"{V1}/edge/alerts").json()
    assert [a["alert_id"] for a in everything][:2] == ["a-2", "a-1"]       # newest first
    since = client.get(f"{V1}/edge/alerts", params={"since": (ts + timedelta(minutes=30)).isoformat()}).json()
    assert [a["alert_id"] for a in since] == ["a-2"]


def test_observations_idempotent(client: TestClient) -> None:
    obs = Observation(client_id=str(uuid.uuid4()), field_id="dlg-ww-01",
                      observed_at=datetime(2026, 5, 2, 9, 30, tzinfo=timezone.utc), kind="disease",
                      disease="yellow_rust", severity=2, zadoks=37, note="Gelbrost-Nester am Vorgewende",
                      lat=51.81, lon=11.70).model_dump(mode="json")
    r1 = client.post(f"{V1}/observations", json=obs)
    assert r1.status_code == 200 and r1.json() == {"stored": True, "duplicate": False}
    r2 = client.post(f"{V1}/observations", json=obs)                       # PWA outbox replay
    assert r2.json() == {"stored": True, "duplicate": True}
    listed = client.get(f"{V1}/observations", params={"field_id": "dlg-ww-01"}).json()
    assert len(listed) == 1 and Observation.model_validate(listed[0]).note == "Gelbrost-Nester am Vorgewende"
    unknown = dict(obs, client_id=str(uuid.uuid4()), field_id="no-such-field")
    assert client.post(f"{V1}/observations", json=unknown).status_code == 404
    invalid = dict(obs, client_id=str(uuid.uuid4()), severity=9)
    assert client.post(f"{V1}/observations", json=invalid).status_code == 422


def test_store_survives_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGRODUET_EDGE_AUTH", "off")
    monkeypatch.delenv("AGRODUET_EDGE_TOKEN", raising=False)
    db = tmp_path / "persist.db"
    payload = [event("node-p", 1, datetime(2026, 4, 8, tzinfo=timezone.utc))]
    for expected in ({"accepted": 1, "duplicates": 0}, {"accepted": 0, "duplicates": 1}):
        app = api.create_app(db_path=db, pwa_dir=tmp_path / "none", cloud_alert_rules=False)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with TestClient(app) as c:
                assert c.post(f"{V1}/edge/events", json=payload).json() == expected


# ================================================================================================
# NOSTRADAMUS Data Cube scene discovery
# ================================================================================================
class FakeStac:
    def __init__(self, scenes: list[dict[str, Any]] | None = None, error: Exception | None = None) -> None:
        self.scenes, self.error, self.calls, self.closed = scenes or [], error, [], False

    def scene_summaries(self, geometry: dict, start: date, end: date, *, collection: str = "s2_l2a",
                        max_cloud: float | None = None) -> list[dict[str, Any]]:
        self.calls.append((geometry["type"], start, end, collection, max_cloud))
        if self.error is not None:
            raise self.error
        return self.scenes

    def close(self) -> None:
        self.closed = True


def test_eo_scenes_proxy_and_cache(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    scene = {"id": "S2B_MSIL2A_20240522_T32UPC", "date": "2024-05-22", "collection": "s2_l2a",
             "cloud_cover": 3.1, "mgrs_tile": "32UPC", "has_ndvi_bands": True}
    fake = FakeStac([scene])
    countries: list[str] = []
    monkeypatch.setattr(api, "make_stac_client", lambda country: countries.append(country) or fake)
    params = {"field_id": "dlg-ww-01", "start": "2024-05-01", "end": "2024-05-31", "max_cloud": 60}
    r = client.get(f"{V1}/eo/scenes", params=params)
    assert r.status_code == 200 and r.json() == [scene]
    assert fake.calls == [("Polygon", date(2024, 5, 1), date(2024, 5, 31), "s2_l2a", 60.0)] and fake.closed
    assert countries == ["DE"]
    assert client.get(f"{V1}/eo/scenes", params=params).json() == [scene]
    assert len(fake.calls) == 1, "second request served from the cache"
    client.get(f"{V1}/eo/scenes", params={"field_id": "ach-wb-01", "start": "2024-01-01", "end": "2024-01-31"})
    assert countries[-1] == "CY"


def test_eo_scenes_offline_is_graceful_503(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    class StacOfflineError(RuntimeError):
        pass

    monkeypatch.setattr(api, "make_stac_client", lambda country: FakeStac(error=StacOfflineError("not cached")))
    r = client.get(f"{V1}/eo/scenes", params={"field_id": "dlg-ww-01", "start": "2023-01-01", "end": "2023-02-01"})
    assert r.status_code == 503 and r.json()["detail"]["error"] == "offline"
    monkeypatch.setattr(api, "make_stac_client", lambda country: FakeStac(error=ConnectionError("HTTP 500")))
    r2 = client.get(f"{V1}/eo/scenes", params={"field_id": "dlg-ww-01", "start": "2022-01-01", "end": "2022-02-01"})
    assert r2.status_code == 503 and r2.json()["detail"]["error"] in ("upstream_unavailable", "offline")


@pytest.mark.network
def test_eo_scenes_live_nostradamus_stac(client: TestClient) -> None:
    """Live discovery against the NOSTRADAMUS Germany Data Cube (s2_l2a covers 2020-2024)."""
    r = client.get(f"{V1}/eo/scenes", params={"field_id": "dlg-ww-01", "start": "2024-05-01", "end": "2024-05-31"})
    assert r.status_code == 200, r.text
    scenes = r.json()
    assert scenes and all(s["date"].startswith("2024-05") for s in scenes)
