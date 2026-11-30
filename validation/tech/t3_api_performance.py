# SPDX-License-Identifier: Apache-2.0
"""T3 - REST API performance of the risk-card endpoint (real API, uvicorn, localhost, cached data).

``GET /api/v1/fields/{id}/riskcard?date=&lang=`` is measured client-side (httpx, wall time from request
start to the complete JSON body) against ``agroduet.api.main:app`` served by uvicorn with ONE worker
process (the documented way of running the prototype) and ``AGRODUET_OFFLINE=1``, i.e. all weather
comes from the on-disk Open-Meteo/ERA5 cache (``config.CACHE_DIR``) and no request touches the network.

Phases
------
1. **Cold start** (5 server restarts): spawn -> first ``/health`` 200; then the first risk card of a DE
   field (all site data still to be read from disk and parsed), the first card of the Cyprus field (its
   site data still cold), and a new field/date of the already loaded DE site.
2. **Data warm-up** on a fresh server: one card per site and season year 2018-2025 (Greek texts; these keys
   are not used again), so that every weather year needed below is parsed once.
3. **Computed cards** (the server's in-memory card cache cannot help): 200 sequential requests for 200
   distinct (field, replay date) keys, then 20 concurrent requests for 20 further distinct keys.
4. **Server-cache hits**: 20 keys primed once, then 200 sequential requests cycling over them and 20
   concurrent requests (the API keeps replay cards 6 h in an in-process TTL cache).

Every response is checked for HTTP 200 and, for computed cards, validated against ``agroduet.models.RiskCard``.
Output: ``validation/results/tech_t3_api_performance.json``. Usage::

    .venv/Scripts/python.exe validation/tech/t3_api_performance.py [--restarts 5]
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import RESULTS_DIR, ApiServer, machine_info, now_iso, percentiles, pkg_versions, rel, rounded, write_json  # noqa: E402

from agroduet.models import RiskCard  # noqa: E402

OUT = RESULTS_DIR / "tech_t3_api_performance.json"
DE_FIELDS = ("dlg-ww-01", "dlg-ww-02-irr", "dlg-wb-01")
CY_FIELD = "ach-wb-01"
ENV = {"AGRODUET_OFFLINE": "1"}
PCTS = (50, 90, 95, 99)


def card_url(base: str, field: str, day: date, lang: str = "en") -> str:
    return f"{base}/api/v1/fields/{field}/riskcard?date={day.isoformat()}&lang={lang}"


def timed_get(client: httpx.Client, url: str) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        r = client.get(url)
        dt = time.perf_counter() - t0
        return {"url": url, "status": r.status_code, "s": dt, "bytes": len(r.content), "body": r.content}
    except httpx.HTTPError as exc:
        return {"url": url, "status": None, "s": time.perf_counter() - t0, "bytes": 0, "error": repr(exc), "body": b""}


def strip(rec: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in rec.items() if k != "body"}


def measured_dates() -> dict[str, list[date]]:
    """50 distinct replay dates per field in the crops' seasons 2018-2025 (deterministic)."""
    out: dict[str, list[date]] = {}
    for i, f in enumerate(DE_FIELDS):
        ds = [date(y, 4, 1) + timedelta(days=17 * k + 2 * i) for y in range(2018, 2026) for k in range(6)]
        ds += [date(2019, 7, 5) + timedelta(days=i), date(2022, 7, 5) + timedelta(days=i)]
        out[f] = ds
    cy = [date(y, 1, 5) + timedelta(days=17 * k) for y in range(2019, 2026) for k in range(7)]
    cy += [date(2024, 12, 12)]
    out[CY_FIELD] = cy
    return out


def extra_dates() -> dict[str, list[date]]:
    """5 more dates per field for the concurrent computed burst (disjoint from :func:`measured_dates`)."""
    return {f: [date(2020, 5, 10) + timedelta(days=2 * k) for k in range(5)] for f in DE_FIELDS} | \
        {CY_FIELD: [date(2021, 2, 10) + timedelta(days=2 * k) for k in range(5)]}


def concurrent_burst(urls: list[str]) -> dict[str, Any]:
    """Fire all URLs at once from len(urls) threads (one client each, released by a barrier)."""
    barrier = threading.Barrier(len(urls) + 1)
    results: list[dict[str, Any]] = [None] * len(urls)  # type: ignore[list-item]

    def worker(i: int, url: str) -> None:
        with httpx.Client(timeout=300.0) as client:
            client.get(url.split("/api/v1/")[0] + "/api/v1/health")   # open the TCP connection first
            barrier.wait()
            results[i] = timed_get(client, url)

    with ThreadPoolExecutor(max_workers=len(urls)) as pool:
        futs = [pool.submit(worker, i, u) for i, u in enumerate(urls)]
        barrier.wait()
        t0 = time.perf_counter()
        for f in futs:
            f.result()
        wall = time.perf_counter() - t0
    lat = [r["s"] for r in results]
    errors = [strip(r) for r in results if r["status"] != 200]
    return {"requests": len(urls), "wall_s": wall, "throughput_req_per_s": len(urls) / wall,
            "latency_s": percentiles(lat, PCTS), "errors": len(errors), "error_examples": errors[:3],
            "response_bytes": percentiles([r["bytes"] for r in results], (50,)), "_records": results}


def sequential(client: httpx.Client, urls: list[str]) -> dict[str, Any]:
    recs = []
    t0 = time.perf_counter()
    for u in urls:
        recs.append(timed_get(client, u))
    wall = time.perf_counter() - t0
    errors = [strip(r) for r in recs if r["status"] != 200]
    return {"requests": len(urls), "wall_s": wall, "throughput_req_per_s": len(urls) / wall,
            "latency_s": percentiles([r["s"] for r in recs], PCTS), "errors": len(errors),
            "error_examples": errors[:3], "response_bytes": percentiles([r["bytes"] for r in recs], (50, 95)),
            "_records": recs}


def validate_cards(records: list[dict[str, Any]]) -> dict[str, Any]:
    ok, bad = 0, []
    for r in records:
        if r["status"] != 200:
            continue
        try:
            RiskCard.model_validate_json(r["body"])
            ok += 1
        except Exception as exc:  # noqa: BLE001
            bad.append({"url": r["url"], "error": str(exc)[:200]})
    return {"valid_riskcards": ok, "invalid": len(bad), "invalid_examples": bad[:3]}


def cold_starts(n: int) -> list[dict[str, Any]]:
    out = []
    for i in range(n):
        srv = ApiServer(env=ENV)
        try:
            spawn = srv.start()
            with httpx.Client(timeout=600.0) as c:
                de = timed_get(c, card_url(srv.base, "dlg-ww-01", date(2024, 5, 20)))
                cy = timed_get(c, card_url(srv.base, CY_FIELD, date(2025, 2, 20)))
                de2 = timed_get(c, card_url(srv.base, "dlg-wb-01", date(2024, 4, 25)))
                de3 = timed_get(c, card_url(srv.base, "dlg-ww-01", date(2018, 6, 20)))
            out.append({"restart": i + 1, "spawn_to_health_s": spawn,
                        "first_card_de_site_cold_s": de["s"], "first_card_de_status": de["status"],
                        "first_card_cy_site_cold_s": cy["s"], "first_card_cy_status": cy["status"],
                        "new_field_date_de_site_warm_same_year_s": de2["s"], "status_3": de2["status"],
                        "new_date_other_year_de_site_s": de3["s"], "status_4": de3["status"]})
        finally:
            srv.stop()
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--restarts", type=int, default=5)
    args = ap.parse_args(argv)
    res: dict[str, Any] = {"task": "T3 API performance", "generated_at": now_iso(), "machine": machine_info(),
                           "versions": pkg_versions(["fastapi", "starlette", "uvicorn", "httpx", "pydantic", "pandas",
                                                     "numpy", "scipy"]),
                           "setup": {"server": "uvicorn agroduet.api.main:app, 1 worker, 127.0.0.1, log-level warning, "
                                               "AGRODUET_OFFLINE=1 (on-disk ERA5/Open-Meteo cache only, no network)",
                                     "client": "httpx 0.29 in the same machine; latency = wall time request start -> "
                                               "full body received (keep-alive connection)",
                                     "endpoint": "GET /api/v1/fields/{field}/riskcard?date=YYYY-MM-DD&lang=en (replay dates)",
                                     "note": "client and server share this machine's CPUs; numbers are for this laptop, "
                                             "not for a production deployment"}}
    # ---- 1. cold starts -------------------------------------------------------------------------------
    cs = cold_starts(args.restarts)
    res["cold_start"] = {
        "runs": cs,
        "spawn_to_health_s": percentiles([r["spawn_to_health_s"] for r in cs], (50,)),
        "first_card_de_site_cold_s": percentiles([r["first_card_de_site_cold_s"] for r in cs], (50,)),
        "first_card_cy_site_cold_s": percentiles([r["first_card_cy_site_cold_s"] for r in cs], (50,)),
        "new_field_date_de_site_warm_same_year_s": percentiles([r["new_field_date_de_site_warm_same_year_s"] for r in cs], (50,)),
        "new_date_other_year_de_site_s": percentiles([r["new_date_other_year_de_site_s"] for r in cs], (50,)),
        "all_status_200": all(r[k] == 200 for r in cs for k in ("first_card_de_status", "first_card_cy_status",
                                                               "status_3", "status_4")),
        "what": "first card after process start = imports done, every weather year read from the gzip CSV cache and "
                "parsed (1991-2024 daily + hourly of the card's season) + the card computation",
    }
    print("cold start:", json.dumps(rounded({k: v for k, v in res["cold_start"].items() if k != "runs"}, 3)))

    # ---- 2.-4. load tests on one fresh server ------------------------------------------------------------
    srv = ApiServer(env=ENV)
    try:
        res["server_spawn_to_health_s"] = srv.start()
        dates = measured_dates()
        with httpx.Client(timeout=600.0) as c:
            warm = []
            for f, years in ((DE_FIELDS[0], range(2018, 2026)), (CY_FIELD, range(2019, 2026))):
                for y in years:
                    d = date(y, 5, 11) if f != CY_FIELD else date(y, 3, 11)
                    warm.append(timed_get(c, card_url(srv.base, f, d, "el")))
            res["data_warmup"] = {"requests": len(warm), "latency_s": percentiles([r["s"] for r in warm], (50,)),
                                  "first_request_s": warm[0]["s"], "errors": sum(r["status"] != 200 for r in warm)}
            # 3. computed cards: 200 distinct keys, interleaved fields
            urls = [card_url(srv.base, f, dates[f][k]) for k in range(50) for f in (*DE_FIELDS, CY_FIELD)]
            assert len(set(urls)) == 200
            seq_c = sequential(c, urls)
            seq_c["validation"] = validate_cards(seq_c["_records"])
            seq_c["per_field_latency_p50_s"] = {
                f: percentiles([r["s"] for r in seq_c["_records"] if f"/fields/{f}/" in r["url"]], (50,))["p50"]
                for f in (*DE_FIELDS, CY_FIELD)}
            ex = extra_dates()
            burst_urls = [card_url(srv.base, f, d) for f in (*DE_FIELDS, CY_FIELD) for d in ex[f]]
            assert len(set(burst_urls) & set(urls)) == 0 and len(burst_urls) == 20
            con_c = concurrent_burst(burst_urls)
            con_c["validation"] = validate_cards(con_c["_records"])
            # 4. server-cache hits
            hit_keys = urls[:20]
            prime = [timed_get(c, u) for u in hit_keys]
            seq_h = sequential(c, [hit_keys[i % 20] for i in range(200)])
            con_h = concurrent_burst(hit_keys)
        res["computed_cards"] = {"sequential_200": seq_c, "concurrent_20": con_c,
                                 "what": "distinct (field, date) keys: the card is computed for every request from "
                                         "weather already parsed in memory (data cached, card not cached)"}
        res["server_cache_hits"] = {"prime_requests": len(prime), "prime_errors": sum(r["status"] != 200 for r in prime),
                                    "sequential_200": seq_h, "concurrent_20": con_h,
                                    "what": "keys already computed: answered from the API's in-process TTL cache "
                                            "(replay cards are kept 6 h, LRU 256 entries)"}
        all_recs = (seq_c["_records"] + con_c["_records"] + seq_h["_records"] + con_h["_records"])
        res["error_rate"] = {"requests": len(all_recs), "non_200": sum(r["status"] != 200 for r in all_recs),
                             "rate": sum(r["status"] != 200 for r in all_recs) / len(all_recs)}
        res["api_log_tail"] = srv.log_tail(20)
    finally:
        srv.stop()
    for block in (res["computed_cards"], res["server_cache_hits"]):
        for k in ("sequential_200", "concurrent_20"):
            block[k].pop("_records", None)
    write_json(OUT, rounded(res, 4))
    summary = {k: {kk: rounded(res[k][kk]["latency_s"], 3) for kk in ("sequential_200", "concurrent_20")}
               for k in ("computed_cards", "server_cache_hits")}
    print(json.dumps(summary, indent=1))
    print("error rate:", res["error_rate"], "written", rel(OUT))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
