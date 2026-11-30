# SPDX-License-Identifier: Apache-2.0
"""T4 - PWA (Tier C) checks in the INSTALLED Google Chrome against the REAL AgroDuet API.

The API (``agroduet.api.main:app``, uvicorn, temporary SQLite store) serves the PWA at ``/``; Chrome is driven
headless through the Playwright Python package (``channel="chrome"``, fallback ``msedge``; no Playwright
browser download). Scripted, Lighthouse-like checks:

1. **Static/installability**: web app manifest fields and icon sizes, ``index.html`` head (lang,
   viewport, description, theme colour, CSP), and whether the server compresses responses.
2. **App-shell size**: the 37 files of the service-worker precache list (``pwa/sw.js``) on disk (raw and
   gzip-6), the bytes Chrome transferred for a first visit (Resource Timing of the page and of the service
   worker's precache requests) and for a repeat visit (service worker active).
3. **Time to first render on slow 3G**: CDP ``Network.emulateNetworkConditions`` with Puppeteer's
   "Slow 3G" preset (2,000 ms latency, 50,000 B/s down and up = ((500*1000)/8)*0.8, verified in
   puppeteer-core 22.15.0 ``PredefinedNetworkConditions``), optionally with a 4x CPU slowdown
   (``Emulation.setCPUThrottlingRate``; Lighthouse 11.7.1 ``mobileSlow4G`` uses cpuSlowdownMultiplier 4).
   First visit (fresh profile, empty caches) and repeat visit (service worker installed); 3 runs each.
   Metrics: first paint, first contentful paint (FCP), largest contentful paint (LCP), DOMContentLoaded,
   load, and "content ready" (all 4 field cards show their risk level / the risk card is rendered),
   all in ms since navigation start (browser clock).
4. **Offline reload and outbox sync**: card and field list loaded online, then the API process is STOPPED
   and Chrome is switched offline; (a) a reload must render the cached card and the start URL; (b) without
   a reload ("connection lost while the app is open") a scouting observation is queued in the IndexedDB
   outbox, the API is restarted on the same port and Chrome goes online, and the observation must reach the
   API's SQLite store exactly once (time from reconnect to stored is measured). (c) Counter-check: the same
   flows against the unchanged app behind ``t4_novary_app.py``, a test-only wrapper that removes the
   ``Vary`` header from non-API responses, to confirm the root cause of the offline-start failure T4 found
   (CORS middleware adds ``Vary: Origin`` to static files; ``sw.js`` ``shellStrategy`` uses
   ``caches.match(req)`` without ``ignoreVary``; Chrome sends ``Origin`` with module-script requests).
5. **Accessibility**: axe-core 4.14.1 (``validation/tech/vendor/``, SHA-256 checked) injected into the page;
   violations by impact for the field list and the risk card in EN and DE, mobile (390x844) and desktop
   (1280x800), plus the "Why?" drawer (EN, DE, mobile).

Evidence: ``validation/results/tech_t4_pwa.json``, ``tech_t4_axe.json`` (violation details) and the PNGs in
``validation/results/tech_t4_screenshots/``. Usage::

    .venv/Scripts/python.exe validation/tech/t4_pwa.py [--runs 3]
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import sys
import time
import uuid
from datetime import date
from pathlib import Path
from typing import Any, Callable

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (RESULTS_DIR, ROOT, TECH_DIR, ApiServer, machine_info, now_iso, percentiles,  # noqa: E402
                    pkg_versions, rel, rounded, write_json)

OUT = RESULTS_DIR / "tech_t4_pwa.json"
OUT_AXE = RESULTS_DIR / "tech_t4_axe.json"
SHOTS = RESULTS_DIR / "tech_t4_screenshots"
PWA = ROOT / "pwa"
AXE = TECH_DIR / "vendor" / "axe-core-4.14.1" / "axe.min.js"
AXE_SHA256 = "29348999450cdf2849a8e70b7912fc2da85a849da39c0d0d5394f51d4a9ed95c"
SLOW_3G = {"offline": False, "latency": 2000, "downloadThroughput": 50000, "uploadThroughput": 50000}
MOBILE = {"viewport": {"width": 390, "height": 844}, "device_scale_factor": 2, "is_mobile": True, "has_touch": True}
DESKTOP = {"viewport": {"width": 1280, "height": 800}, "device_scale_factor": 1}
CARD_ROUTE = "#/field/dlg-ww-01?date=2024-05-20"
CARD_API = "api/v1/fields/dlg-ww-01/riskcard?date=2024-05-20"

SETTINGS = """((lang) => { try { const k = 'agroduet.settings.v1';
  const s = JSON.parse(localStorage.getItem(k) || '{}'); s.tiles = false; s.lang = lang;
  localStorage.setItem(k, JSON.stringify(s)); } catch (e) {} })"""
PROBE = """(() => {
  window.__t4 = {};
  const mark = (k) => { if (!(k in window.__t4)) window.__t4[k] = performance.now(); };
  const check = () => {
    const levels = document.querySelectorAll('[data-testid="field-card-level"]').length;
    if (levels >= 4 && !document.querySelector('.fc-level [aria-busy="true"]')) mark('field_list_ready');
    if (document.querySelector('[data-testid="risk-card"]')) mark('risk_card_ready');
  };
  new MutationObserver(check).observe(document, { subtree: true, childList: true, attributes: true });
  try { new PerformanceObserver((l) => { for (const e of l.getEntries()) window.__t4.lcp = e.startTime; })
        .observe({ type: 'largest-contentful-paint', buffered: true }); } catch (e) {}
})();"""
METRICS = """() => {
  const nav = performance.getEntriesByType('navigation')[0];
  const paints = Object.fromEntries(performance.getEntriesByType('paint').map((e) => [e.name, e.startTime]));
  const res = performance.getEntriesByType('resource').map((e) => ({ name: e.name, type: e.initiatorType,
    transfer: e.transferSize, encoded: e.encodedBodySize, decoded: e.decodedBodySize, sw: e.workerStart > 0 }));
  return { nav: nav ? { transfer: nav.transferSize, encoded: nav.encodedBodySize, responseStart: nav.responseStart,
                        dcl: nav.domContentLoadedEventEnd, load: nav.loadEventEnd, sw: nav.workerStart > 0 } : null,
           paints, res, probe: Object.assign({}, window.__t4 || {}) };
}"""
SW_RESOURCES = """() => performance.getEntriesByType('resource').map((e) => ({ name: e.name, transfer: e.transferSize,
  encoded: e.encodedBodySize, decoded: e.decodedBodySize }))"""
IDB_OUTBOX = """async () => {
  const db = await new Promise((res, rej) => { const r = indexedDB.open('agroduet'); r.onsuccess = () => res(r.result); r.onerror = () => rej(r.error); });
  if (!db.objectStoreNames.contains('outbox')) { db.close(); return []; }
  const items = await new Promise((res, rej) => { const q = db.transaction('outbox', 'readonly').objectStore('outbox').getAll(); q.onsuccess = () => res(q.result); q.onerror = () => rej(q.error); });
  db.close(); return items; }"""


# ----------------------------------------------------------------------------------------------- helpers
def launch(pw: Any) -> Any:
    errors = []
    for channel in ("chrome", "msedge"):
        try:
            return pw.chromium.launch(channel=channel, headless=True)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{channel}: {exc}")
    raise SystemExit("no installed Chrome or Edge could be launched: " + " | ".join(errors))


def new_page(browser: Any, opts: dict, lang: str = "en", probe: bool = True) -> tuple[Any, Any, list[str]]:
    ctx = browser.new_context(**opts)
    ctx.add_init_script(script=f"{SETTINGS}({json.dumps(lang)});")
    if probe:
        ctx.add_init_script(script=PROBE)
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(f"pageerror: {exc}"))
    page.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}") if m.type == "error" else None)
    return ctx, page, errors


def wait_for(page: Any, fn: Callable[[], Any], what: str, timeout_s: float = 120.0, step_ms: int = 100) -> Any:
    deadline = time.perf_counter() + timeout_s
    while time.perf_counter() < deadline:
        v = fn()
        if v:
            return v
        page.wait_for_timeout(step_ms)
    raise TimeoutError(f"timed out waiting for {what}")


def sw_ready(page: Any, timeout_s: float = 120.0) -> None:
    page.evaluate("async () => { await navigator.serviceWorker.ready; }")
    wait_for(page, lambda: page.evaluate("navigator.serviceWorker.controller !== null"), "SW controls page", timeout_s)


def relevant_errors(errors: list[str]) -> list[str]:
    return [e for e in errors if "Failed to load resource" not in e]


def shell_files() -> list[str]:
    text = (PWA / "sw.js").read_text(encoding="utf-8")
    block = re.search(r"const SHELL = \[(.*?)\];", text, re.S)
    assert block, "SHELL list not found in sw.js"
    return re.findall(r"'([^']+)'", block.group(1))


def sw_version() -> str:
    m = re.search(r"const VERSION = '([^']+)'", (PWA / "sw.js").read_text(encoding="utf-8"))
    return m.group(1) if m else "?"


# ----------------------------------------------------------------------------------------------- 1 + 2
def static_checks(base: str) -> dict[str, Any]:
    from PIL import Image

    out: dict[str, Any] = {}
    with httpx.Client(timeout=30.0) as c:
        man = c.get(base + "/manifest.webmanifest")
        m = man.json()
        icons = []
        for ic in m.get("icons", []):
            r = c.get(base + "/" + ic["src"])
            size = None
            if ic.get("type") == "image/png" and r.status_code == 200:
                from io import BytesIO
                size = list(Image.open(BytesIO(r.content)).size)
            icons.append({"src": ic["src"], "declared": ic.get("sizes"), "purpose": ic.get("purpose"),
                          "status": r.status_code, "actual_px": size})
        out["manifest"] = {
            "status": man.status_code, "content_type": man.headers.get("content-type"),
            "name": m.get("name"), "short_name": m.get("short_name"), "start_url": m.get("start_url"),
            "scope": m.get("scope"), "display": m.get("display"), "theme_color": m.get("theme_color"),
            "background_color": m.get("background_color"), "lang": m.get("lang"), "icons": icons,
            "has_192_png": any(i["actual_px"] == [192, 192] for i in icons),
            "has_512_png": any(i["actual_px"] == [512, 512] for i in icons),
            "has_maskable": any("maskable" in (i["purpose"] or "") for i in icons),
            "display_standalone_or_fullscreen": m.get("display") in ("standalone", "fullscreen", "minimal-ui"),
        }
        idx = c.get(base + "/", headers={"Accept-Encoding": "gzip, deflate, br"})
        html = idx.text
        out["index_html"] = {
            "status": idx.status_code, "html_lang": (re.search(r"<html[^>]*lang=\"([^\"]+)\"", html) or [None, None])[1],
            "meta_viewport": bool(re.search(r"<meta name=\"viewport\"", html)),
            "meta_description": bool(re.search(r"<meta name=\"description\"", html)),
            "theme_color": bool(re.search(r"<meta name=\"theme-color\"", html)),
            "csp_meta": (re.search(r"Content-Security-Policy\" content=\"([^\"]+)\"", html) or [None, None])[1],
            "title": (re.search(r"<title>([^<]*)</title>", html) or [None, None])[1],
            "apple_touch_icon": "apple-touch-icon" in html, "manifest_link": "rel=\"manifest\"" in html,
            "noscript_fallback": "<noscript>" in html,
        }
        served = []
        for f in ["sw.js", *shell_files()]:
            r = c.get(base + "/" + f, headers={"Accept-Encoding": "gzip, deflate, br"})
            served.append({"file": f, "status": r.status_code, "content_encoding": r.headers.get("content-encoding"),
                           "content_length": int(r.headers.get("content-length", len(r.content))),
                           "decoded_bytes": len(r.content),   # httpx decodes gzip: the file as the app sees it
                           "cache_control": r.headers.get("cache-control"), "etag": bool(r.headers.get("etag"))})
    out["served_shell"] = {"files": len(served), "all_200": all(s["status"] == 200 for s in served),
                           "compressed_responses": sum(1 for s in served if s["content_encoding"]),
                           "bytes_sent_uncompressed": sum(s["decoded_bytes"] for s in served),
                           "bytes_sent_on_the_wire": sum(s["content_length"] for s in served),   # Content-Length
                           "cache_control_values": sorted({str(s["cache_control"]) for s in served}),
                           "with_etag": sum(1 for s in served if s["etag"])}
    return out


def shell_on_disk() -> dict[str, Any]:
    files = ["sw.js", *shell_files()]
    rows = []
    for f in files:
        data = (PWA / f).read_bytes()
        rows.append({"file": f, "bytes": len(data), "gzip6": len(gzip.compress(data, 6, mtime=0))})
    leaflet = [r for r in rows if r["file"].startswith("vendor/leaflet/")]
    own = [r for r in rows if not r["file"].startswith("vendor/")]
    return {"files": len(rows), "precache_list_entries": len(files) - 1, "sw_version": sw_version(),
            "raw_bytes_total": sum(r["bytes"] for r in rows), "gzip6_bytes_total": sum(r["gzip6"] for r in rows),
            "own_code_raw_bytes": sum(r["bytes"] for r in own), "own_code_gzip6_bytes": sum(r["gzip6"] for r in own),
            "leaflet_raw_bytes": sum(r["bytes"] for r in leaflet), "leaflet_gzip6_bytes": sum(r["gzip6"] for r in leaflet),
            "largest": sorted(rows, key=lambda r: -r["bytes"])[:8], "per_file": rows,
            "method": "sizes of the files listed in pwa/sw.js SHELL (+ sw.js) on disk; gzip6 = Python gzip level 6 "
                      "of every file (the API compresses the text files with level 6 since the fix of D7, not the "
                      "PNG images; static_checks.served_shell shows what it actually sent)"}


# ----------------------------------------------------------------------------------------------- 3
def classify(res: list[dict[str, Any]], base: str) -> dict[str, int]:
    out = {"shell_and_static": 0, "api_json": 0, "other": 0, "requests": len(res)}
    for r in res:
        key = "api_json" if "/api/v1/" in r["name"] else ("shell_and_static" if r["name"].startswith(base) else "other")
        out[key] += r["transfer"] or 0
    return out


def visit_metrics(page: Any, base: str, ready_key: str, timeout_s: float = 300.0) -> dict[str, Any]:
    wait_for(page, lambda: page.evaluate(f"window.__t4 && window.__t4.{ready_key}"), ready_key, timeout_s, 50)
    page.wait_for_timeout(300)
    m = page.evaluate(METRICS)
    return {"first_paint_ms": m["paints"].get("first-paint"), "fcp_ms": m["paints"].get("first-contentful-paint"),
            "lcp_ms": m["probe"].get("lcp"), "dcl_ms": (m["nav"] or {}).get("dcl"), "load_ms": (m["nav"] or {}).get("load"),
            "content_ready_ms": m["probe"].get(ready_key), "nav_transfer_bytes": (m["nav"] or {}).get("transfer"),
            "navigation_served_by_sw": (m["nav"] or {}).get("sw"),
            "resource_transfer_bytes": classify(m["res"], base),
            "resources_served_by_sw": sum(1 for r in m["res"] if r["sw"]), "_resources": m["res"]}


def throttled_runs(browser: Any, base: str, route: str, ready_key: str, runs: int, cpu: float | None,
                   opts: dict) -> dict[str, Any]:
    first, repeat = [], []
    sw_install: list[dict[str, Any]] = []
    for i in range(runs):
        ctx, page, errors = new_page(browser, opts)
        try:
            cdp = ctx.new_cdp_session(page)
            cdp.send("Network.enable")
            cdp.send("Network.emulateNetworkConditions", SLOW_3G)
            if cpu:
                cdp.send("Emulation.setCPUThrottlingRate", {"rate": cpu})
            page.goto(base + "/" + route, wait_until="commit", timeout=300_000)
            f = visit_metrics(page, base, ready_key)
            f.pop("_resources")
            sw_ready(page, 300)
            sws = ctx.service_workers
            if sws:
                wait_for(page, lambda: page.evaluate(
                    "async () => (await navigator.serviceWorker.getRegistration()).active?.state") == "activated",
                    "SW activated", 300)
                ent = sws[0].evaluate(SW_RESOURCES)
                sw_install.append({"requests": len(ent), "transfer_bytes": sum(e["transfer"] or 0 for e in ent)})
            page.reload(wait_until="commit", timeout=300_000)
            r = visit_metrics(page, base, ready_key)
            r.pop("_resources")
            f["console_errors"] = relevant_errors(errors)
            first.append(f)
            repeat.append(r)
        finally:
            ctx.close()

    def agg(rows: list[dict[str, Any]], k: str) -> dict[str, Any]:
        return percentiles([r[k] for r in rows if r.get(k) is not None], (50,))
    keys = ("first_paint_ms", "fcp_ms", "lcp_ms", "dcl_ms", "load_ms", "content_ready_ms")
    return {"route": route, "network": SLOW_3G, "cpu_slowdown": cpu or 1, "runs": runs,
            "first_visit": {k: agg(first, k) for k in keys}, "repeat_visit_sw": {k: agg(repeat, k) for k in keys},
            "first_visit_runs": first, "repeat_visit_runs": repeat, "sw_precache_during_first_visit": sw_install}


def transfer_unthrottled(browser: Any, base: str) -> dict[str, Any]:
    """Bytes on the wire for a first visit (page + SW precache) and a repeat visit, no throttling."""
    ctx, page, errors = new_page(browser, MOBILE)
    try:
        page.goto(base + "/#/", wait_until="commit")
        first = visit_metrics(page, base, "field_list_ready")
        sw_ready(page)
        wait_for(page, lambda: page.evaluate(
            "async () => (await navigator.serviceWorker.getRegistration()).active?.state") == "activated", "SW activated")
        sw_ent = ctx.service_workers[0].evaluate(SW_RESOURCES) if ctx.service_workers else []
        shell = set(shell_files())
        pre = [e for e in sw_ent if e["name"].replace(base + "/", "").split("?")[0] in shell]
        page.reload(wait_until="commit")
        rep = visit_metrics(page, base, "field_list_ready")
        page.wait_for_timeout(1500)
        sw_after = ctx.service_workers[0].evaluate(SW_RESOURCES) if ctx.service_workers else []
        new_sw = sw_after[len(sw_ent):] if len(sw_after) >= len(sw_ent) else sw_after
        page_res = first.pop("_resources")
        rep_res = rep.pop("_resources")
        return {
            "first_visit_page": {"navigation_bytes": first["nav_transfer_bytes"], **first["resource_transfer_bytes"],
                                 "decoded_bytes_shell": sum(r["decoded"] or 0 for r in page_res if "/api/v1/" not in r["name"])},
            "first_visit_sw_precache": {"requests": len(pre), "transfer_bytes": sum(e["transfer"] or 0 for e in pre),
                                        "decoded_bytes": sum(e["decoded"] or 0 for e in pre)},
            "first_visit_total_bytes": (first["nav_transfer_bytes"] or 0) + first["resource_transfer_bytes"]["shell_and_static"]
            + first["resource_transfer_bytes"]["api_json"] + sum(e["transfer"] or 0 for e in pre),
            "repeat_visit_page": {"navigation_bytes": rep["nav_transfer_bytes"], "navigation_served_by_sw": rep["navigation_served_by_sw"],
                                  **rep["resource_transfer_bytes"], "resources_served_by_sw": rep["resources_served_by_sw"],
                                  "requests": len(rep_res)},
            "repeat_visit_sw_network": {"requests": len(new_sw), "transfer_bytes": sum(e["transfer"] or 0 for e in new_sw),
                                        "urls": sorted({e["name"].replace(base, "") for e in new_sw})[:20]},
            "console_errors": relevant_errors(errors),
            "note": "Resource Timing transferSize (headers + body as received); the service worker's precache requests "
                    "are read from the worker's own performance timeline",
        }
    finally:
        ctx.close()


# ----------------------------------------------------------------------------------------------- 4
def submit_observation(page: Any, note: str) -> None:
    page.get_by_test_id("scout-link").click()
    page.get_by_test_id("scout-form").wait_for(timeout=30_000)
    page.get_by_test_id("scout-kind").select_option("disease")
    page.get_by_test_id("scout-disease").select_option("brown_rust")
    page.get_by_test_id("scout-severity-2").check()
    page.get_by_test_id("scout-zadoks").fill("61")
    page.get_by_test_id("scout-note").fill(note)
    page.get_by_test_id("scout-submit").click()
    page.get_by_test_id("scout-status").wait_for(timeout=30_000)


def offline_flow(browser: Any, srv: ApiServer, *, reload_offline: bool, tag: str) -> dict[str, Any]:
    """Online load -> API stopped + Chrome offline -> [reload] -> outbox -> API restarted + online -> sync.

    ``reload_offline=False`` is the "connection lost while the app is open" case (no page reload).
    """
    base = srv.base
    out: dict[str, Any] = {"server": srv.app, "reload_offline": reload_offline}
    ctx, page, errors = new_page(browser, MOBILE, probe=False)
    sw504: list[str] = []
    page.on("response", lambda r: sw504.append(r.url.replace(base, "")) if r.status == 504 else None)
    try:
        page.goto(base + "/#/")
        wait_for(page, lambda: page.locator('[data-testid="field-card-level"]').count() >= 4, "field list", 180)
        sw_ready(page)
        page.goto(base + "/" + CARD_ROUTE)
        page.get_by_test_id("risk-card").wait_for(timeout=180_000)
        card_url = f"{base}/{CARD_API}&lang=en"
        out["card_cached_with_fetch_time"] = wait_for(page, lambda: page.evaluate(
            "async (u) => { const r = await caches.match(u); return r ? r.headers.get('X-AgroDuet-Fetched-At') : null; }",
            card_url), "card in SW data cache", 60)
        online_gs = page.get_by_test_id("growth-stage").inner_text().strip()
        # --- offline: stop the API process (real network failure) and emulate offline in Chrome
        srv.stop()
        ctx.set_offline(True)
        page.wait_for_timeout(500)
        if reload_offline:
            t0 = time.perf_counter()
            page.reload()
            try:
                page.get_by_test_id("risk-card").wait_for(timeout=30_000)
                out["offline_reload_ok"] = True
                out["offline_reload_card_visible_s"] = round(time.perf_counter() - t0, 3)
                out["offline_growth_stage_equals_online"] = page.get_by_test_id("growth-stage").inner_text().strip() == online_gs
                out["offline_banner"] = page.get_by_test_id("banner-network").inner_text().strip()[:160]
            except Exception:  # noqa: BLE001 - the failure itself is the result
                out["offline_reload_ok"] = False
                out["main_text_after_30s"] = page.locator("main").inner_text().strip()[:120]
            out["responses_504_from_service_worker"] = sorted(set(sw504))
            page.screenshot(path=str(SHOTS / f"{tag}_offline_reload_risk_card_mobile.png"))
            if not out["offline_reload_ok"]:
                out["console_errors"] = relevant_errors(errors)
                return out
            # start_url offline (installability criterion): full navigation (reload) of ./#/
            page.goto(base + "/#/")
            t1 = time.perf_counter()
            page.reload()
            try:
                wait_for(page, lambda: page.locator('[data-testid="field-card-level"]').count() >= 4, "offline list", 30)
                out["offline_start_url_ok"] = True
                out["offline_start_url_render_s"] = round(time.perf_counter() - t1, 3)
            except TimeoutError:
                out["offline_start_url_ok"] = False
            page.screenshot(path=str(SHOTS / f"{tag}_offline_start_url_field_list_mobile.png"))
            page.goto(base + "/" + CARD_ROUTE)
            page.get_by_test_id("risk-card").wait_for(timeout=30_000)
        out["net_status_offline"] = page.get_by_test_id("net-status").inner_text().strip()
        out["navigator_onLine"] = page.evaluate("navigator.onLine")
        # --- scouting observation offline -> IndexedDB outbox
        note = f"T4 {tag} outbox test {uuid.uuid4().hex[:8]}"
        submit_observation(page, note)
        items = wait_for(page, lambda: page.evaluate(IDB_OUTBOX), "outbox item", 30)
        out["outbox_after_offline_submit"] = [{"status": i.get("status"), "endpoint": (i.get("endpoint") or "").replace(base, "")}
                                              for i in items]
        out["outbox_count_chip"] = page.get_by_test_id("outbox-count").inner_text().strip()
        client_id = items[0]["body"]["client_id"]
        page.screenshot(path=str(SHOTS / f"{tag}_offline_outbox_pending_mobile.png"), full_page=True)
        # --- back online: restart the API on the same port and database, lift the emulation
        out["api_restart_s"] = round(srv.start(), 3)
        t2 = time.perf_counter()
        ctx.set_offline(False)
        with httpx.Client(timeout=10.0) as c:
            def stored() -> list[dict[str, Any]]:
                r = c.get(f"{base}/api/v1/observations", params={"field_id": "dlg-ww-01", "limit": 500})
                return [o for o in r.json() if o["client_id"] == client_id] if r.status_code == 200 else []
            got = wait_for(page, stored, "observation stored", 60, 50)
            out["reconnect_to_stored_s"] = round(time.perf_counter() - t2, 3)
            wait_for(page, lambda: page.evaluate(IDB_OUTBOX) == [], "outbox empty", 60)
            out["reconnect_to_outbox_empty_s"] = round(time.perf_counter() - t2, 3)
            page.wait_for_timeout(1500)
            out["stored_copies"] = len(stored())
        out["stored_observation_matches"] = (got[0]["note"] == note and got[0]["disease"] == "brown_rust"
                                             and got[0]["severity"] == 2 and got[0]["zadoks"] == 61)
        out["outbox_chip_hidden_after_sync"] = page.get_by_test_id("outbox-chip").is_hidden()
        page.screenshot(path=str(SHOTS / f"{tag}_online_after_outbox_sync_mobile.png"))
        out["console_errors"] = relevant_errors(errors)
    finally:
        ctx.close()
    return out


# ----------------------------------------------------------------------------------------------- 5
def axe_scan(browser: Any, base: str, view: str, lang: str, vp_name: str, opts: dict,
             axe_src: str) -> tuple[dict[str, Any], dict[str, Any]]:
    ctx, page, errors = new_page(browser, opts, lang=lang)
    try:
        route = "#/" if view == "field_list" else CARD_ROUTE
        page.goto(base + "/" + route)
        if view == "field_list":
            wait_for(page, lambda: page.evaluate("window.__t4 && window.__t4.field_list_ready"), "list", 180)
        else:
            page.get_by_test_id("risk-card").wait_for(timeout=180_000)
            page.wait_for_selector(".leaflet-interactive", timeout=30_000)
        if view == "why_drawer":
            page.locator('[data-testid="recommendation"] [data-testid="why-button"]').first.click()
            page.get_by_test_id("why-dialog").wait_for(timeout=30_000)
        page.wait_for_timeout(500)
        page.evaluate(axe_src + "\n;void 0;")
        res = page.evaluate("""async () => {
          const r = await axe.run(document, { resultTypes: ['violations', 'incomplete'] });
          const slim = (v) => ({ id: v.id, impact: v.impact, tags: v.tags, help: v.help, helpUrl: v.helpUrl,
            nodes: v.nodes.map((n) => ({ target: n.target, html: (n.html || '').slice(0, 220),
                                         summary: (n.failureSummary || '').slice(0, 300) })) });
          return { version: axe.version, violations: r.violations.map(slim), incomplete: r.incomplete.map(slim),
                   passes: r.passes.length, inapplicable: r.inapplicable.length, url: r.url };
        }""")
        shot = SHOTS / f"axe_{view}_{lang}_{vp_name}.png"
        page.screenshot(path=str(shot), full_page=(view != "field_list" or vp_name == "mobile"))
        by_impact: dict[str, int] = {"critical": 0, "serious": 0, "moderate": 0, "minor": 0}
        nodes_by_impact: dict[str, int] = {"critical": 0, "serious": 0, "moderate": 0, "minor": 0}
        for v in res["violations"]:
            by_impact[v["impact"] or "minor"] += 1
            nodes_by_impact[v["impact"] or "minor"] += len(v["nodes"])
        wcag = [v["id"] for v in res["violations"] if any(t.startswith("wcag") for t in v["tags"])]
        summary = {"view": view, "lang": lang, "viewport": vp_name, "html_lang": page.evaluate("document.documentElement.lang"),
                   "axe_version": res["version"], "violation_rules_by_impact": by_impact,
                   "violation_nodes_by_impact": nodes_by_impact,
                   "violation_rules": [f"{v['id']} ({v['impact']}, {len(v['nodes'])} nodes)" for v in res["violations"]],
                   "wcag_tagged_violation_rules": wcag,
                   "best_practice_only_rules": [v["id"] for v in res["violations"] if v["id"] not in wcag],
                   "incomplete_needs_review": [f"{v['id']} ({len(v['nodes'])} nodes)" for v in res["incomplete"]],
                   "rules_passed": res["passes"], "rules_inapplicable": res["inapplicable"],
                   "screenshot": rel(shot), "console_errors": relevant_errors(errors)}
        return summary, {"view": view, "lang": lang, "viewport": vp_name, "violations": res["violations"],
                         "incomplete": res["incomplete"]}
    finally:
        ctx.close()


# ----------------------------------------------------------------------------------------------- main
def warm_server(base: str) -> dict[str, Any]:
    today = date.today().isoformat()
    urls = [f"{base}/api/v1/fields", f"{base}/api/v1/sites", f"{base}/api/v1/i18n/en", f"{base}/api/v1/i18n/de"]
    for f in ("dlg-ww-01", "dlg-ww-02-irr", "dlg-wb-01", "ach-wb-01"):
        for lang in ("en", "de"):
            urls.append(f"{base}/api/v1/fields/{f}/riskcard?date={today}&lang={lang}")
            urls.append(f"{base}/api/v1/fields/{f}/riskcard?lang={lang}")
    for lang in ("en", "de"):
        urls.append(f"{base}/{CARD_API}&lang={lang}")
    status = {}
    t0 = time.perf_counter()
    with httpx.Client(timeout=600.0) as c:
        for u in urls:
            status[u.replace(base, "")] = c.get(u).status_code
    return {"requests": len(urls), "wall_s": round(time.perf_counter() - t0, 2),
            "non_200": {k: v for k, v in status.items() if v != 200}}


def section(res: dict[str, Any], key: str, fn: Callable[[], Any]) -> None:
    """Run one check; a crash is recorded (and the remaining checks still run)."""
    try:
        res[key] = fn()
    except Exception as exc:  # noqa: BLE001
        res[key] = {"error": f"{type(exc).__name__}: {exc}"[:600]}


def dedupe_screenshots(folder: Path) -> dict[str, str]:
    """Delete screenshots that are byte-identical to another one in ``folder`` (e.g. the outbox views of
    the as-shipped and the counter-check run); return ``{removed: kept}`` for the evidence JSON."""
    import hashlib

    seen: dict[str, Path] = {}
    removed: dict[str, str] = {}
    for path in sorted(folder.glob("*.png")):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest in seen:
            removed[rel(path)] = rel(seen[digest])
            path.unlink()
        else:
            seen[digest] = path
    return removed


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--runs", type=int, default=3)
    args = ap.parse_args(argv)
    from playwright.sync_api import sync_playwright

    SHOTS.mkdir(parents=True, exist_ok=True)
    axe_bytes = AXE.read_bytes()
    axe_ok = hashlib.sha256(axe_bytes).hexdigest() == AXE_SHA256
    if not axe_ok:
        raise SystemExit("axe.min.js SHA-256 mismatch - refusing to inject it")
    axe_src = axe_bytes.decode("utf-8")
    srv = ApiServer()
    alt = ApiServer(app="t4_novary_app:app", app_dir=TECH_DIR)
    res: dict[str, Any] = {"task": "T4 PWA checks", "generated_at": now_iso(), "machine": machine_info(),
                           "versions": pkg_versions(["playwright", "fastapi", "starlette", "uvicorn"]),
                           "axe_core": {"version": "4.14.1", "sha256": AXE_SHA256, "verified": axe_ok},
                           "network_profile_slow_3g": SLOW_3G}
    raw: list[dict[str, Any]] = []
    try:
        res["api_spawn_to_health_s"] = round(srv.start(), 3)
        res["server_warmup"] = warm_server(srv.base)
        section(res, "static_checks", lambda: static_checks(srv.base))
        section(res, "app_shell_on_disk", shell_on_disk)
        with sync_playwright() as pw:
            browser = launch(pw)
            res["browser"] = {"version": browser.version, "channel": "chrome (installed)", "headless": True}
            section(res, "transfer_unthrottled", lambda: transfer_unthrottled(browser, srv.base))
            res["slow3g"] = {}
            section(res["slow3g"], "field_list_mobile",
                    lambda: throttled_runs(browser, srv.base, "#/", "field_list_ready", args.runs, None, MOBILE))
            section(res["slow3g"], "field_list_mobile_cpu4x",
                    lambda: throttled_runs(browser, srv.base, "#/", "field_list_ready", args.runs, 4, MOBILE))
            section(res["slow3g"], "risk_card_mobile",
                    lambda: throttled_runs(browser, srv.base, CARD_ROUTE, "risk_card_ready", args.runs, None, MOBILE))
            scans = []
            for view, lang, vp_name, opts in ([(v, l, n, o) for v in ("field_list", "risk_card") for l in ("en", "de")
                                               for n, o in (("mobile", MOBILE), ("desktop", DESKTOP))]
                                              + [("why_drawer", l, "mobile", MOBILE) for l in ("en", "de")]):
                try:
                    s, r = axe_scan(browser, srv.base, view, lang, vp_name, opts, axe_src)
                    scans.append(s)
                    raw.append(r)
                except Exception as exc:  # noqa: BLE001
                    scans.append({"view": view, "lang": lang, "viewport": vp_name, "error": str(exc)[:400]})
            res["accessibility_axe"] = scans
            res["offline_api_as_shipped"] = {}
            section(res["offline_api_as_shipped"], "reload_while_offline",
                    lambda: offline_flow(browser, srv, reload_offline=True, tag="shipped"))
            if srv.proc is None:
                srv.start()
            section(res["offline_api_as_shipped"], "outbox_connection_lost_while_open",
                    lambda: offline_flow(browser, srv, reload_offline=False, tag="shipped_noreload"))
            # counter-check: unchanged app behind a test-only wrapper that drops `Vary` on non-API responses
            res["counter_check_no_vary_on_static_files"] = {"server": "validation/tech/t4_novary_app.py (test-only wrapper)"}
            alt.start()
            warm_server(alt.base)
            section(res["counter_check_no_vary_on_static_files"], "reload_while_offline_and_outbox",
                    lambda: offline_flow(browser, alt, reload_offline=True, tag="novary"))
            if alt.proc is None:
                alt.start()
            section(res["counter_check_no_vary_on_static_files"], "transfer_unthrottled",
                    lambda: transfer_unthrottled(browser, alt.base))
            section(res["counter_check_no_vary_on_static_files"], "slow3g_field_list_mobile",
                    lambda: throttled_runs(browser, alt.base, "#/", "field_list_ready", args.runs, None, MOBILE))
            # measured, not assumed: did the worker re-fetch app-shell files on the repeat visit? (it did before
            # the fix of D1, when Vary: Origin on static files made its cache lookups miss)
            refetched = [u for u in (res.get("transfer_unthrottled", {}).get("repeat_visit_sw_network", {})
                                     .get("urls") or []) if u.lstrip("/").split("?")[0] in set(shell_files())]
            res["slow3g"]["validity_note"] = (
                "Network.emulateNetworkConditions throttles the page target only; requests that the service worker "
                "itself sends to the network are not throttled. First visits (no service worker yet) are fully "
                "throttled and valid. " + (
                    f"With the API as shipped, the worker re-fetched {len(refetched)} app-shell file(s) on the repeat "
                    "visit (transfer_unthrottled.repeat_visit_sw_network), so the as-shipped repeat-visit times are NOT "
                    "valid slow-3G figures." if refetched else
                    "With the API as shipped, the worker re-fetched no app-shell file on the repeat visit "
                    "(see transfer_unthrottled.repeat_visit_sw_network for the requests it made): the shell came "
                    "from its caches, as in the counter-check.")
                + " The counter-check repeat visit (Vary removed from static files) is served from the caches.")
            browser.close()
        res["api_log_tail"] = srv.log_tail(20)
    finally:
        srv.stop()
        alt.stop()
        res["duplicate_screenshots_removed"] = dedupe_screenshots(SHOTS)
        write_json(OUT_AXE, {"generated_at": res["generated_at"], "axe_core": res["axe_core"], "scans": raw})
        write_json(OUT, rounded(res, 2))
    for k, v in res.get("slow3g", {}).items():
        if isinstance(v, dict):   # skip the validity_note string
            print(k, json.dumps(rounded({kk: vv for kk, vv in v.items() if kk in ("first_visit", "repeat_visit_sw", "error")}, 0)))
    print(json.dumps(res.get("transfer_unthrottled"), indent=1)[:2500])
    for s in res.get("accessibility_axe", []):
        print(s.get("view"), s.get("lang"), s.get("viewport"), s.get("violation_rules_by_impact"), s.get("violation_rules"),
              s.get("error"))
    print(json.dumps(res.get("offline_api_as_shipped"), indent=1))
    print(json.dumps(res.get("counter_check_no_vary_on_static_files"), indent=1)[:3000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
