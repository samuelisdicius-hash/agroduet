# SPDX-License-Identifier: Apache-2.0
"""End-to-end tests of the AgroDuet PWA in the INSTALLED Google Chrome (fallback: Microsoft Edge),
driven by the Python Playwright package against the stdlib dev server (pwa/dev_server.py, a
``http.server`` subclass that also mocks POST /api/v1/observations).

Core scenario (test_offline_reload_and_outbox_replay):
  0. the dev server answers static files with ``Vary: Origin`` (like a CORS-enabled server or CDN, and
     like the AgroDuet API before the fix of defect D1), so the offline reload below also checks that
     the service worker finds its precached modules regardless of ``Vary``;
  1. page loads in mock mode, the service worker registers, activates and controls the page;
  2. the risk card is stored in the service-worker data cache with its fetch time;
  3. the server is STOPPED and the browser is switched offline (context.set_offline(True));
     a reload still renders the risk card from the cache, with offline / saved-data banners;
  4. a scouting observation submitted offline stays in the IndexedDB outbox;
  5. the server is restarted and the browser goes online (set_offline(False)): the outbox is
     replayed, the server receives exactly one contract-valid Observation, the outbox empties.

Other tests: API-mode stale-while-revalidate, the live card on the next day while offline (newest
saved card), OpenStreetMap tiles only after an explicit opt-in, 360 px layout / touch targets /
keyboard / ARIA, unique landmark names on cards with several economic boxes (defect D8), language
switching, economic recalculation with user prices, stale banner, and the
screenshots pwa_*.png (mobile 390x844 @2x, desktop 1280x800; written to a temporary folder unless
AGRODUET_WRITE_EVIDENCE=1, then to validation/results/screenshots/).

Run (from prototype/):  .venv/Scripts/python.exe -m pytest pwa/tests -m slow
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import pytest

import dev_server
from agroduet.models import Observation, RiskCard

pytestmark = pytest.mark.slow
sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect
expect.set_options(timeout=20_000)

MOBILE = {"viewport": {"width": 390, "height": 844}, "device_scale_factor": 2, "is_mobile": True, "has_touch": True}
NARROW = {"viewport": {"width": 360, "height": 740}, "device_scale_factor": 1}
DESKTOP = {"viewport": {"width": 1280, "height": 800}, "device_scale_factor": 1}
# Screenshots/tests must not depend on openstreetmap.org (not needed, and not ours to load-test):
# switch the optional online map background off unless a test changed the setting.
NO_TILES = """(() => { try { const k = 'agroduet.settings.v1';
  const s = JSON.parse(localStorage.getItem(k) || '{}');
  if (s.tiles === undefined) { s.tiles = false; localStorage.setItem(k, JSON.stringify(s)); }
} catch (e) {} })();"""
IDB_OUTBOX = """async () => {
  const db = await new Promise((res, rej) => { const r = indexedDB.open('agroduet'); r.onsuccess = () => res(r.result); r.onerror = () => rej(r.error); });
  if (!db.objectStoreNames.contains('outbox')) { db.close(); return []; }
  const items = await new Promise((res, rej) => { const q = db.transaction('outbox', 'readonly').objectStore('outbox').getAll(); q.onsuccess = () => res(q.result); q.onerror = () => rej(q.error); });
  db.close(); return items; }"""
CACHED = """async (url) => { const r = await caches.match(url);
  return r ? {fetchedAt: r.headers.get('X-AgroDuet-Fetched-At'), type: r.headers.get('Content-Type')} : null; }"""
RAW_KEY = re.compile(r"\b(?:driver|limitation|gs|rec|disease|kind|decision|source|outlook|drought|econ|why|card|field)\.[a-z0-9_]+\b")
# Fixed "now" for screenshots so the mock cards (offline-valid until 2026-12-30 08:00 UTC, the
# engine's 30-day replay validity) never show as stale in the images, whenever tests are re-run.
SHOT_TIME = min(datetime.now(timezone.utc), datetime(2026, 12, 29, 23, 0, tzinfo=timezone.utc))


def open_page(browser, options):
    """New isolated context (fresh service worker / caches / IndexedDB) and page; collects errors."""
    context = browser.new_context(**options)
    context.add_init_script(NO_TILES)
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(f"pageerror: {exc}"))
    page.on("console", lambda msg: errors.append(f"console.{msg.type}: {msg.text}") if msg.type == "error" else None)
    return context, page, errors


def assert_no_app_errors(errors: list[str]) -> None:
    """No uncaught exceptions / console errors (network failures while offline are expected)."""
    relevant = [e for e in errors if "Failed to load resource" not in e]
    assert not relevant, relevant


def wait_for(page, predicate, message: str, timeout_s: float = 20.0, interval_ms: int = 250):
    """Poll `predicate()` while letting the browser run (page.wait_for_timeout pumps events)."""
    for _ in range(int(timeout_s * 1000 / interval_ms)):
        value = predicate()
        if value:
            return value
        page.wait_for_timeout(interval_ms)
    raise AssertionError(f"timed out waiting for: {message}")


def wait_for_service_worker(page) -> None:
    """Registered, activated (ready resolves already while 'activating') and controlling the page.
    (Polls with page.evaluate: page.wait_for_function(<string>) needs eval, which the app's CSP forbids.)"""
    page.evaluate("async () => { await navigator.serviceWorker.ready; }")
    wait_for(page, lambda: page.evaluate("navigator.serviceWorker.controller !== null"), "service worker controls the page")
    wait_for(page, lambda: page.evaluate(
        "async () => (await navigator.serviceWorker.getRegistration()).active.state") == "activated",
        "service worker activated")


def stop_quietly(srv) -> None:
    if srv is not None:
        try:
            dev_server.stop(srv)
        except Exception:
            pass


# ---------------------------------------------------------------------------------- core scenario
def test_offline_reload_and_outbox_replay(browser, screenshot_dir):
    store = dev_server.ObservationStore()
    server = dev_server.start_in_thread(store=store)
    port, base = server.server_address[1], server.base_url
    restarted = None
    context, page, errors = open_page(browser, MOBILE)
    try:
        # 0) static files carry "Vary: Origin" (regression D1: the worker's Vary-aware lookup missed the
        #    precached modules, because Chrome sends Origin with module-script requests only) --------
        with urllib.request.urlopen(base + "src/app.js", timeout=10) as resp:
            assert resp.headers["Vary"] == "Origin"
        # 1-2) load, service worker active, risk card cached with its fetch time ------------------
        page.goto(base + "?mock=1#/field/dlg-ww-01?date=2024-05-20")
        expect(page.get_by_test_id("risk-card")).to_be_visible()
        wait_for_service_worker(page)
        card_url = base + "mock/riskcards/dlg-ww-01_2024-05-20.json"
        cached = wait_for(page, lambda: page.evaluate(CACHED, card_url), "risk card in the data cache")
        fetched_at = datetime.fromisoformat(cached["fetchedAt"].replace("Z", "+00:00"))
        assert abs((datetime.now(timezone.utc) - fetched_at).total_seconds()) < 300
        for shell_file in ("index.html", "src/app.js", "vendor/leaflet/leaflet.js", "i18n/de.json"):
            assert page.evaluate("async (u) => !!(await caches.match(u))", base + shell_file), shell_file

        # 3) offline: stop the server (real network failure) AND emulate offline, then reload ------
        stop_quietly(server)
        context.set_offline(True)
        page.reload()
        expect(page.get_by_test_id("risk-card")).to_be_visible()
        assert page.evaluate("navigator.onLine") is False
        expect(page.get_by_test_id("growth-stage")).to_contain_text("Z39")
        expect(page.locator('[data-testid="disease-row"][data-disease="septoria_tritici"]')).to_contain_text("High")
        expect(page.get_by_test_id("recommendation").first).to_contain_text("Septoria leaf blotch")
        expect(page.get_by_test_id("net-status")).to_contain_text("Offline")
        # one offline banner that states when the shown (cached) data was fetched
        expect(page.get_by_test_id("banner-network")).to_contain_text("You are offline. Showing data saved on")
        expect(page.get_by_test_id("banner-mock")).to_be_visible()
        page.screenshot(path=str(screenshot_dir / "pwa_mobile_offline_risk_card.png"))

        # 4) scouting observation while offline -> IndexedDB outbox --------------------------------
        page.get_by_test_id("scout-link").click()
        expect(page.get_by_test_id("scout-form")).to_be_visible()
        expect(page.get_by_test_id("scout-field")).to_have_value("dlg-ww-01")
        page.get_by_test_id("scout-kind").select_option("disease")
        page.get_by_test_id("scout-disease").select_option("septoria_tritici")
        page.get_by_test_id("scout-severity-3").check()
        page.get_by_test_id("scout-zadoks").fill("39")
        page.get_by_test_id("scout-note").fill("Offline test: pycnidia on leaf 3")
        page.get_by_test_id("scout-submit").click()
        expect(page.get_by_test_id("scout-status")).to_contain_text("Saved on this device")
        expect(page.get_by_test_id("outbox-count")).to_have_text("1 to send")
        expect(page.get_by_test_id("outbox-item")).to_have_count(1)
        page.wait_for_timeout(2000)                       # give any (failing) sync attempt time to run
        items = page.evaluate(IDB_OUTBOX)
        assert len(items) == 1 and items[0]["status"] == "pending", items
        body = items[0]["body"]
        obs = Observation.model_validate(body)            # the queued body follows the contract
        assert (obs.field_id, obs.kind, obs.disease, obs.severity, obs.zadoks) == ("dlg-ww-01", "disease", "septoria_tritici", 3, 39)
        assert obs.note == "Offline test: pycnidia on leaf 3" and obs.observed_at.tzinfo is not None
        assert items[0]["endpoint"] == base + "api/v1/observations"
        assert store.items == {}                          # nothing reached the server while offline
        tags = page.evaluate("async () => { const r = await navigator.serviceWorker.ready; return r.sync ? await r.sync.getTags() : null; }")
        if tags is not None:                              # Background Sync (Chromium): registered while pending
            assert "agroduet-outbox" in tags
        page.screenshot(path=str(screenshot_dir / "pwa_mobile_offline_outbox.png"), full_page=True)

        # 5) back online: restart the server on the same origin, lift the emulation ---------------
        restarted = dev_server.start_in_thread(port=port, store=store)
        context.set_offline(False)
        wait_for(page, lambda: body["client_id"] in store.items, "outbox replay reached the server", timeout_s=60)
        expect(page.get_by_test_id("outbox-chip")).to_be_hidden()
        wait_for(page, lambda: page.evaluate(IDB_OUTBOX) == [], "outbox emptied after replay")
        assert list(store.items) == [body["client_id"]]   # exactly one stored observation (idempotent)
        stored = Observation.model_validate(store.items[body["client_id"]])
        assert stored.client_id == obs.client_id and stored.severity == 3
        expect(page.get_by_test_id("net-status")).to_contain_text("Online")
        assert_no_app_errors(errors)
    finally:
        context.close()
        stop_quietly(server)
        stop_quietly(restarted)


SW_MESSAGES = """(() => { window.__swMessages = [];
  if (navigator.serviceWorker) navigator.serviceWorker.addEventListener('message', (e) => window.__swMessages.push(e.data)); })();"""


def test_api_mode_uses_stale_while_revalidate(browser, server):
    """Without ?mock=1 the PWA uses /api/v1 (here: emulated by the dev server): cached responses
    are shown immediately, revalidated in the background, and changed data reaches the screen."""
    base = server.base_url
    path = "/api/v1/fields/dlg-ww-01/riskcard?date=2024-05-20&lang=en"
    url = base + path[1:]
    requests_for = lambda: sum(1 for _, m, p, _s in server.request_log if m == "GET" and p == path)  # noqa: E731
    context, page, errors = open_page(browser, MOBILE)
    context.add_init_script(SW_MESSAGES)
    try:
        page.goto(base + "#/field/dlg-ww-01?date=2024-05-20")
        expect(page.get_by_test_id("risk-card")).to_be_visible()
        expect(page.get_by_test_id("banner-mock")).to_be_visible()      # server flagged data as mock
        wait_for_service_worker(page)
        wait_for(page, lambda: page.evaluate(CACHED, url), "API response cached")
        before = requests_for()
        state, fetched = page.evaluate("""async (u) => { const r = await fetch(u);
            return [r.headers.get('X-AgroDuet-Cache'), r.headers.get('X-AgroDuet-Fetched-At')]; }""", url)
        assert state == "hit" and fetched                                  # served from cache, with fetch time
        wait_for(page, lambda: requests_for() > before, "background revalidation request")
        update = wait_for(page, lambda: [m for m in page.evaluate("window.__swMessages")
                                         if m.get("type") == "DATA_UPDATED" and m.get("url") == url], "DATA_UPDATED message")
        assert update[-1]["changed"] is False                             # same data -> no re-render

        # the server now has newer data: shown from cache first, then replaced automatically
        newer = page.evaluate("async (u) => (await fetch(u)).json()", url)
        newer["growth_stage"]["zadoks"] = 41
        newer["overall_level"] = "moderate"
        server.overrides[path] = newer
        page.reload()
        expect(page.get_by_test_id("risk-card")).to_be_visible()
        expect(page.get_by_test_id("growth-stage")).to_contain_text("Z41", timeout=20_000)
        expect(page.get_by_test_id("overall-level")).to_have_attribute("data-level", "moderate")
        server.overrides.clear()

        context.set_offline(True)
        page.reload()
        expect(page.get_by_test_id("risk-card")).to_be_visible()
        expect(page.get_by_test_id("banner-network")).to_be_visible()
        context.set_offline(False)
        page.goto(base + "#/field/dlg-ww-01?date=2023-01-01")              # no card for this date
        expect(page.get_by_test_id("card-message")).to_contain_text("No risk card")
        assert_no_app_errors(errors)
    finally:
        context.close()


# --------------------------------------------------------------------------- accessibility basics
TOUCH_TARGETS = """() => {
  const sel = 'button, a.btn, a.field-card, .main-nav a, .chip-outbox, input:not([type=checkbox]):not([type=radio]), select, textarea, .seg-option span, .check-row, .src-link, .leaflet-bar a';
  const bad = [];
  for (const el of document.querySelectorAll(sel)) {
    if (el.closest('[hidden]') || el.closest('dialog:not([open])')) continue;
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height || getComputedStyle(el).visibility === 'hidden') continue;
    if (r.width < 43.5 || r.height < 43.5) bad.push(`${el.tagName}.${el.className} ${Math.round(r.width)}x${Math.round(r.height)} ${(el.textContent || '').trim().slice(0, 24)}`);
  }
  return bad; }"""
UNLABELLED = """() => [...document.querySelectorAll('input, select, textarea')]
  .filter((el) => el.type !== 'hidden' && !(el.labels && el.labels.length) && !el.getAttribute('aria-label') && !el.closest('label'))
  .map((el) => el.outerHTML.slice(0, 80))"""


def test_accessibility_basics_at_360px(browser, server):
    base = server.base_url
    context, page, errors = open_page(browser, NARROW)
    try:
        routes = ["#/", "#/field/dlg-ww-01?date=2024-05-20", "#/field/dlg-ww-02-irr?date=2018-06-20",
                  "#/scout/dlg-ww-01", "#/settings"]
        for route in routes:
            page.goto(base + "?mock=1" + route)
            page.wait_for_load_state("networkidle")
            expect(page.locator("main h1")).to_be_visible()
            if "field/" in route:
                expect(page.get_by_test_id("risk-card")).to_be_visible()
                page.wait_for_selector(".leaflet-bar a")
            overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
            assert overflow <= 0, f"{route}: horizontal scroll of {overflow}px at 360px width"
            assert page.evaluate(TOUCH_TARGETS) == [], route
            assert page.evaluate(UNLABELLED) == [], route
            assert page.evaluate("[...document.images].every((i) => i.hasAttribute('alt'))"), route
            assert not RAW_KEY.findall(page.locator("main").inner_text()), route
        for role in ("banner", "navigation", "main", "contentinfo"):
            expect(page.get_by_role(role)).to_have_count(1)
        assert page.evaluate("document.documentElement.lang") == "en"

        # keyboard: skip link (first Tab after a fresh page load), then the "Why?" drawer
        page.goto(base + "?mock=1#/field/dlg-ww-01?date=2024-05-20")
        page.reload()
        expect(page.get_by_test_id("risk-card")).to_be_visible()
        page.keyboard.press("Tab")
        assert page.evaluate("document.activeElement.classList.contains('skip-link')")
        page.keyboard.press("Enter")
        assert page.evaluate("document.activeElement.id") == "main"
        why = page.locator('[data-testid="recommendation"] [data-testid="why-button"]').first
        why.focus()
        page.keyboard.press("Enter")
        dialog = page.get_by_test_id("why-dialog")
        expect(dialog).to_have_attribute("open", "")
        assert page.evaluate("document.getElementById('why-dialog').contains(document.activeElement)")
        expect(dialog.get_by_test_id("why-drivers")).to_be_visible()
        expect(dialog.get_by_test_id("why-sources")).to_contain_text("NOSTRADAMUS")
        expect(dialog.get_by_test_id("why-limitations")).to_contain_text("mock data")
        page.keyboard.press("Escape")
        expect(dialog).not_to_have_attribute("open", "")
        assert page.evaluate("document.activeElement.dataset.testid") == "why-button"
        assert_no_app_errors(errors)
    finally:
        context.close()


def test_field_cards_show_no_stray_null(browser, server):
    """Regression: each field card on the start page filled its growth-stage line with the DOM's
    replaceChildren() and passed null when the card was not a fallback; the DOM turns null into the
    text "null", so every card read "Z61 · Flowering" followed by "null" (found on 2026-12-01 in the
    field-list screenshots). The line must hold the stage and, for a fallback card only, the saved date."""
    context, page, errors = open_page(browser, DESKTOP)
    try:
        page.goto(server.base_url + "?mock=1#/?date=2024-05-20")
        expect(page.get_by_test_id("field-card-level")).to_have_count(4)      # all four cards settled
        lines = page.locator('[data-testid="field-card"] .fc-gs').all_inner_texts()
        assert len(lines) == 4, lines
        assert sum(bool(re.search(r"Z\d+ · ", s)) for s in lines) == 2, lines   # mock cards of 2024-05-20
        assert [s for s in lines if "null" in s] == [], lines
        expect(page.get_by_test_id("saved-card-date")).to_have_count(0)
        assert_no_app_errors(errors)
    finally:
        context.close()


PWA_DIR = Path(__file__).resolve().parent.parent
# axe-core as vendored and SHA-256-checked for T4 (validation/tech/t4_pwa.py); used here for one rule only
AXE = PWA_DIR.parent / "validation" / "tech" / "vendor" / "axe-core-4.14.1" / "axe.min.js"
AXE_SHA256 = "29348999450cdf2849a8e70b7912fc2da85a849da39c0d0d5394f51d4a9ed95c"
REGION_NAMES = """() => [...document.querySelectorAll('section[aria-label], section[aria-labelledby], [role="region"]')]
  .filter((el) => !el.closest('[hidden]'))
  .map((el) => el.getAttribute('aria-label') || (el.getAttribute('aria-labelledby') || '').split(/\\s+/)
    .map((id) => (document.getElementById(id) || {}).textContent || '').join(' ').trim())"""
LANG_SETTING = """((lang) => { try { const k = 'agroduet.settings.v1';
  const s = JSON.parse(localStorage.getItem(k) || '{}'); s.lang = lang; localStorage.setItem(k, JSON.stringify(s)); }
  catch (e) {} })"""


def _card_with_two_treat_items() -> dict:
    """The mock card of 2024-05-20 plus a second "treat" item (brown rust), as the engine's real card for
    that date has (Section 7.1 of the validation report: brown rust and powdery mildew both "treat")."""
    card = json.loads((PWA_DIR / "mock" / "riskcards" / "dlg-ww-01_2024-05-20.json").read_text(encoding="utf-8"))
    first = next(r for r in card["recommendations"] if r["kind"] == "fungicide")
    second = copy.deepcopy(first)
    second["id"] = first["id"].replace(first["target"], "brown_rust")
    second["target"] = "brown_rust"
    second["explanation"]["params"]["disease"] = "disease.brown_rust"
    second["explanation"]["text"] = None
    card["recommendations"].insert(1, second)
    RiskCard.model_validate(card)                          # still a contract-valid card
    return card


@pytest.mark.parametrize("lang", ["en", "de", "lt", "el"])
def test_economic_boxes_have_unique_landmark_names(browser, server, lang):
    """Regression D8: every economic box is a region landmark named "Economic check per hectare", so a
    card with two "treat" items had two landmarks with the same name (axe-core landmark-unique, T4). The
    name now includes the recommendation (kind and target), in all four languages."""
    base = server.base_url
    card = _card_with_two_treat_items()
    for code in ("en", "de", "lt", "el"):
        server.overrides[f"/api/v1/fields/dlg-ww-01/riskcard?date=2024-05-20&lang={code}"] = card
    context, page, errors = open_page(browser, MOBILE)
    context.add_init_script(script=f"{LANG_SETTING}({json.dumps(lang)});")
    try:
        page.goto(base + "#/field/dlg-ww-01?date=2024-05-20")        # API mode: the server sends this card
        boxes = page.get_by_test_id("econ-box")
        expect(boxes).to_have_count(2)
        assert page.evaluate("document.documentElement.lang") == lang
        names = page.evaluate(REGION_NAMES)
        assert len(names) == len(set(names)), names
        econ = boxes.evaluate_all("(els) => els.map((e) => e.getAttribute('aria-label'))")
        assert len(set(econ)) == 2 and all(n.strip() for n in econ), econ
        i18n = json.loads((PWA_DIR / "i18n" / f"{lang}.json").read_text(encoding="utf-8"))
        for target in ("septoria_tritici", "brown_rust"):
            rec = f"{i18n['kind.fungicide']} ({i18n[f'disease.{target}']})"
            assert i18n["econ.title_for"].replace("{rec}", rec) in econ, (target, econ)
        if AXE.is_file() and hashlib.sha256(AXE.read_bytes()).hexdigest() == AXE_SHA256:
            page.evaluate(AXE.read_text(encoding="utf-8") + "\n;void 0;")
            violations = page.evaluate("""async () => (await axe.run(document,
                { runOnly: { type: 'rule', values: ['landmark-unique'] } })).violations.map((v) => v.id)""")
            assert violations == []
        assert_no_app_errors(errors)
    finally:
        context.close()


# ------------------------------------------------------------------------------ i18n / settings
@pytest.mark.parametrize("lang,nav,disease", [
    ("de", "Schläge", "Septoria-Blattdürre"),
    ("lt", "Laukai", "Lapų septoriozė"),
    ("el", "Αγροτεμάχια", "Σεπτορίωση φύλλων"),
    ("en", "Fields", "Septoria leaf blotch"),
])
def test_language_switch(browser, server, lang, nav, disease):
    base = server.base_url
    context, page, errors = open_page(browser, MOBILE)
    try:
        page.goto(base + "?mock=1#/settings")
        page.get_by_test_id("lang-select").select_option(lang)
        expect(page.locator('.main-nav a[data-nav="fields"]')).to_have_text(nav)
        assert page.evaluate("document.documentElement.lang") == lang
        page.goto(base + "?mock=1#/field/dlg-ww-01?date=2024-05-20")   # persisted in localStorage
        expect(page.get_by_test_id("risk-card")).to_be_visible()
        expect(page.get_by_test_id("recommendation").first).to_contain_text(disease)  # template rendered locally
        text = page.locator("main").inner_text()
        assert not RAW_KEY.findall(text), RAW_KEY.findall(text)
        assert "{" not in text
        assert_no_app_errors(errors)
    finally:
        context.close()


def test_economic_override_recalculates_decision(browser, server):
    base = server.base_url
    context, page, errors = open_page(browser, MOBILE)
    try:
        page.goto(base + "?mock=1#/field/dlg-ww-02-irr?date=2018-06-20")
        econ = page.get_by_test_id("econ-box").first
        expect(econ.get_by_test_id("decision")).to_have_attribute("data-decision", "borderline")   # server value
        page.goto(base + "?mock=1#/settings")
        page.get_by_test_id("price-input").fill("300")
        page.get_by_test_id("price-input").press("Tab")
        page.get_by_test_id("cost-input").fill("40")
        page.get_by_test_id("cost-input").press("Tab")
        expect(page.get_by_test_id("settings-status")).to_have_text("Saved.")
        page.goto(base + "?mock=1#/field/dlg-ww-02-irr?date=2018-06-20")
        econ = page.get_by_test_id("econ-box").first
        # 0.39 t/ha x 0.70 x 300 EUR/t = 81.90 EUR/ha avoidable; minus 40 EUR/ha = +41.90 -> treat
        expect(econ.get_by_test_id("decision")).to_have_attribute("data-decision", "treat")
        expect(econ.get_by_test_id("net-benefit")).to_have_text("+€42")
        expect(econ.get_by_test_id("econ-recalc")).to_contain_text("Borderline")
        unit = page.evaluate("""async (u) => { const m = await import(u);
            const e = {yield_potential_t_ha: 9, expected_loss_t_ha: 0.5, avoidable_loss_eur_ha: 73.5,
                       treatment_cost_eur_ha: 60, net_benefit_eur_ha: 13.5, price_eur_t: 210, decision: 'treat'};
            return [m.decide(5), m.decide(10.5), m.decide(-10.5), m.decide(10), m.impliedEfficacy(e),
                    m.effectiveEconomic(e, {price: null, cost: null}).recalculated,
                    m.effectiveEconomic(e, {price: 150, cost: null}).decision,     // 52.5 - 60 = -7.5
                    m.effectiveEconomic(e, {price: 120, cost: null}).decision,     // 42 - 60 = -18
                    m.effectiveEconomic(e, {price: null, cost: 80}).net_benefit_eur_ha,
                    m.effectiveEconomic(e, {price: 210, cost: 60}).serverCustom,  // server already used them
                    m.overrideParams({price: 0, cost: 0}),
                    m.impliedEfficacy({...e, expected_loss_t_ha: 0})]; }""", base + "src/economics.js")
        assert unit == ["borderline", "treat", "do_not_treat", "borderline", pytest.approx(0.7), False, "borderline",
                        "do_not_treat", pytest.approx(-6.5), True, {"treatment_cost_eur_ha": 0}, 0]
        assert_no_app_errors(errors)
    finally:
        context.close()


USER_PRICES = """(() => { const k = 'agroduet.settings.v1';
  const s = JSON.parse(localStorage.getItem(k) || '{}'); s.price = 300; s.cost = 40;
  localStorage.setItem(k, JSON.stringify(s)); })();"""


def test_api_mode_sends_user_prices_to_the_server(browser, server):
    """API mode: price/cost overrides go to the server as query parameters; if the server applied
    them its numbers are shown as they are, otherwise the app recalculates on the device."""
    base = server.base_url
    path = "/api/v1/fields/dlg-ww-02-irr/riskcard?date=2018-06-20&lang=en&price_eur_t=300&treatment_cost_eur_ha=40"
    context, page, errors = open_page(browser, MOBILE)
    context.add_init_script(USER_PRICES)
    try:
        page.goto(base + "#/field/dlg-ww-02-irr?date=2018-06-20")
        econ = page.get_by_test_id("econ-box").first
        expect(econ.get_by_test_id("decision")).to_have_attribute("data-decision", "treat")
        assert any(p == path for _, m, p, _s in server.request_log if m == "GET"), "overrides not sent"
        expect(econ.get_by_test_id("econ-recalc")).to_be_visible()      # dev server ignored them
        wait_for_service_worker(page)

        # a server that applies the overrides: its assessment is shown unchanged
        card = page.evaluate("async (u) => (await fetch(u)).json()", base + path[1:])
        rec = next(r for r in card["recommendations"] if r["economic"])
        rec["economic"].update(price_eur_t=300.0, treatment_cost_eur_ha=40.0, avoidable_loss_eur_ha=81.9,
                               net_benefit_eur_ha=41.9, decision="treat")
        server.overrides[path] = card
        page.reload()
        expect(page.get_by_test_id("econ-server-custom").first).to_be_visible(timeout=20_000)
        expect(page.get_by_test_id("econ-recalc")).to_have_count(0)
        assert_no_app_errors(errors)
    finally:
        context.close()


def test_stale_banner_after_offline_valid_until(browser, server):
    base = server.base_url
    for fixed, stale in (("2027-01-15T12:00:00Z", True), ("2026-11-30T12:00:00Z", False)):
        context, page, errors = open_page(browser, MOBILE)
        try:
            page.clock.set_fixed_time(fixed)
            page.goto(base + "?mock=1#/field/dlg-ww-01?date=2024-05-20")
            expect(page.get_by_test_id("risk-card")).to_be_visible()
            banner = page.get_by_test_id("banner-stale")
            if stale:
                expect(banner).to_contain_text("expired")
            else:
                expect(banner).to_have_count(0)
            assert_no_app_errors(errors)
        finally:
            context.close()


# ------------------------------------------------------------ live card on the next day, offline
BERLIN = {**MOBILE, "timezone_id": "Europe/Berlin"}


def test_live_card_on_the_next_day_offline_shows_the_newest_saved_card(browser, server):
    """Regression (review 2026-11-30): the live card was requested with the browser's date in the URL
    (= the offline cache key), so on the next morning offline the saved card was never found. The live
    card is now requested without a date (the server uses the site's own "today"), and when nothing is
    saved for it the newest saved card of the field is shown, with a notice."""
    base = server.base_url
    live_url = base + "api/v1/fields/dlg-ww-01/riskcard?lang=en"
    # A) day 1 online: the live card (no date in the URL) is cached; day 2 offline: still shown
    context = browser.new_context(**BERLIN)
    context.add_init_script(NO_TILES)
    try:
        page = context.new_page()
        page.clock.set_fixed_time("2024-05-20T16:00:00Z")
        page.goto(base + "#/field/dlg-ww-01")
        expect(page.get_by_test_id("risk-card")).to_be_visible()
        assert any(p == "/api/v1/fields/dlg-ww-01/riskcard?lang=en" for _, m, p, _s in server.request_log if m == "GET")
        wait_for_service_worker(page)
        wait_for(page, lambda: page.evaluate(CACHED, live_url), "live card cached under its date-less URL")
        page.close()
        context.set_offline(True)
        page = context.new_page()
        page.clock.set_fixed_time("2024-05-21T05:00:00Z")
        page.goto(base + "#/field/dlg-ww-01")
        expect(page.get_by_test_id("risk-card")).to_be_visible()
        expect(page.get_by_test_id("risk-card")).to_have_attribute("data-date", "2024-05-20")
        expect(page.get_by_test_id("saved-card-notice")).to_contain_text("newest saved card")
        expect(page.get_by_test_id("card-message")).to_have_count(0)
    finally:
        context.close()
    # B) only an explicitly chosen (dated) card was saved; the next day offline the live view falls
    #    back to it instead of "No saved data for this field and date"
    context = browser.new_context(**BERLIN)
    context.add_init_script(NO_TILES)
    try:
        page = context.new_page()
        page.clock.set_fixed_time("2024-05-22T10:00:00Z")
        page.goto(base + "#/field/dlg-ww-01?date=2024-05-20")
        expect(page.get_by_test_id("risk-card")).to_be_visible()
        wait_for_service_worker(page)
        dated = base + "api/v1/fields/dlg-ww-01/riskcard?date=2024-05-20&lang=en"
        wait_for(page, lambda: page.evaluate(CACHED, dated), "dated card cached")
        page.close()
        context.set_offline(True)
        page = context.new_page()
        page.clock.set_fixed_time("2024-05-23T05:00:00Z")
        page.goto(base + "#/field/dlg-ww-01")
        expect(page.get_by_test_id("risk-card")).to_be_visible()
        expect(page.get_by_test_id("risk-card")).to_have_attribute("data-date", "2024-05-20")
        expect(page.get_by_test_id("saved-card-notice")).to_contain_text("today's card is not saved")
        expect(page.get_by_test_id("replay-badge")).to_be_visible()
        expect(page.get_by_test_id("banner-network")).to_be_visible()
        page.goto(base + "#/")                                 # field list: same fallback per field
        expect(page.locator('[data-field-id="dlg-ww-01"] [data-testid="saved-card-date"]')).to_be_visible()
    finally:
        context.close()


# ------------------------------------------------------------------ OpenStreetMap tiles: opt-in only
def test_fresh_profile_requests_no_openstreetmap_tiles(browser, server):
    """Regression (review 2026-11-30): tiles loaded by default and sent the user's IP address and the
    field location to tile.openstreetmap.org without consent. A fresh profile must request none; the
    tiles load only after the user switches them on in Settings."""
    context = browser.new_context(**MOBILE)                   # no NO_TILES init script: real defaults
    tile_requests: list[str] = []

    def block(route):
        tile_requests.append(route.request.url)
        route.abort()

    context.route("https://tile.openstreetmap.org/**", block)
    try:
        page = context.new_page()
        page.goto(server.base_url + "?mock=1#/field/dlg-ww-01?date=2024-05-20")
        expect(page.get_by_test_id("risk-card")).to_be_visible()
        page.wait_for_selector(".leaflet-interactive")
        page.wait_for_timeout(1500)
        assert tile_requests == []
        expect(page.get_by_test_id("map-note")).to_contain_text("switched off")
        page.goto(server.base_url + "?mock=1#/settings")
        tiles = page.locator('input[type="checkbox"]').nth(2)
        assert page.evaluate("JSON.parse(localStorage.getItem('agroduet.settings.v1') || '{}').tiles") in (None, False)
        page.get_by_label("Online map background (OpenStreetMap)").check()
        page.goto(server.base_url + "?mock=1#/field/dlg-ww-01?date=2024-05-20")
        page.wait_for_selector(".leaflet-interactive")
        wait_for(page, lambda: tile_requests, "tile requests after the explicit opt-in")
        del tiles
    finally:
        context.close()


# ---------------------------------------------------------------------------------- screenshots
def _scroll_to(page, testid: str) -> None:
    page.get_by_test_id(testid).first.evaluate("(el) => el.scrollIntoView({block: 'start'})")
    page.wait_for_timeout(300)


def test_screenshots_mobile_and_desktop(browser, server, screenshot_dir):
    """pwa_*.png screenshots of MOCK data. Every image shows the fixed "MOCK DATA - not model output"
    label (asserted before each shot), also when the view is scrolled and the top banner is out of view."""
    base = server.base_url
    shots = []

    def shot(page, name: str, full_page: bool = False) -> None:
        page.wait_for_timeout(300)                          # let async rendering settle
        label = page.locator('[data-testid="mock-watermark"]').last
        expect(label).to_be_visible()
        box = label.bounding_box()
        assert box and 0 <= box["y"] and box["y"] + box["height"] <= page.viewport_size["height"], name
        path = screenshot_dir / f"pwa_{name}.png"
        page.screenshot(path=str(path), full_page=full_page)
        shots.append(path)

    # ---- mobile 390x844 (@2x)
    context, page, errors = open_page(browser, MOBILE)
    try:
        page.clock.set_fixed_time(SHOT_TIME)
        page.goto(base + "?mock=1#/")
        expect(page.get_by_test_id("field-card-level")).to_have_count(4)
        shot(page, "mobile_field_list")
        page.goto(base + "?mock=1#/field/dlg-ww-01?date=2024-05-20")
        expect(page.get_by_test_id("risk-card")).to_be_visible()
        page.wait_for_selector(".leaflet-interactive")
        shot(page, "mobile_field_view")
        _scroll_to(page, "panel-overall")
        shot(page, "mobile_risk_card_septoria")
        _scroll_to(page, "panel-recs")
        shot(page, "mobile_recommendations_economics")
        page.locator('[data-testid="recommendation"] [data-testid="why-button"]').first.click()
        expect(page.get_by_test_id("why-dialog")).to_have_attribute("open", "")
        page.wait_for_timeout(400)
        shot(page, "mobile_why_drawer")
        page.keyboard.press("Escape")
        page.goto(base + "?mock=1#/field/dlg-ww-01?date=2018-06-20")
        expect(page.get_by_test_id("drought-badge")).to_contain_text("Alert")
        _scroll_to(page, "panel-overall")
        shot(page, "mobile_drought_alert")
        page.goto(base + "?mock=1#/field/dlg-ww-02-irr?date=2018-06-20")
        expect(page.get_by_test_id("risk-card")).to_be_visible()
        _scroll_to(page, "panel-recs")
        shot(page, "mobile_irrigation_borderline")
        page.goto(base + "?mock=1#/scout/dlg-ww-01")
        expect(page.get_by_test_id("scout-form")).to_be_visible()
        shot(page, "mobile_scouting_form")
        page.goto(base + "?mock=1#/settings")
        page.get_by_test_id("lang-select").select_option("lt")
        page.get_by_test_id("high-contrast").check()
        page.get_by_test_id("large-text").check()
        expect(page.locator('.main-nav a[data-nav="fields"]')).to_have_text("Laukai")
        shot(page, "mobile_settings_lt_high_contrast")
        page.goto(base + "?mock=1#/field/dlg-ww-01?date=2024-05-20")
        expect(page.get_by_test_id("risk-card")).to_be_visible()
        _scroll_to(page, "panel-disease")
        shot(page, "mobile_risk_card_lt_high_contrast")
        assert_no_app_errors(errors)
    finally:
        context.close()

    # ---- full-page risk card (390 px wide, @1x)
    context, page, errors = open_page(browser, {"viewport": {"width": 390, "height": 844}, "device_scale_factor": 1})
    try:
        page.clock.set_fixed_time(SHOT_TIME)
        page.goto(base + "?mock=1#/field/dlg-ww-01?date=2024-05-20")
        expect(page.get_by_test_id("risk-card")).to_be_visible()
        page.wait_for_selector(".leaflet-interactive")
        shot(page, "mobile_risk_card_full_page", full_page=True)
    finally:
        context.close()

    # ---- desktop 1280x800
    context, page, errors = open_page(browser, DESKTOP)
    try:
        page.clock.set_fixed_time(SHOT_TIME)
        page.goto(base + "?mock=1#/")
        expect(page.get_by_test_id("field-card-level")).to_have_count(4)
        shot(page, "desktop_field_list")
        page.goto(base + "?mock=1#/field/dlg-ww-01?date=2024-05-20")
        expect(page.get_by_test_id("risk-card")).to_be_visible()
        page.wait_for_selector(".leaflet-interactive")
        shot(page, "desktop_field_view")
        page.locator('[data-testid="recommendation"] [data-testid="why-button"]').first.click()
        expect(page.get_by_test_id("why-dialog")).to_have_attribute("open", "")
        page.wait_for_timeout(400)
        shot(page, "desktop_why_drawer")
        assert_no_app_errors(errors)
    finally:
        context.close()

    from PIL import Image

    for path in shots:
        with Image.open(path) as img:
            darkest, _ = img.convert("L").getextrema()
        assert darkest < 100, f"{path.name} looks blank"
