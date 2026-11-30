# SPDX-License-Identifier: Apache-2.0
"""PWA against the REAL AgroDuet API (agroduet.api.main, FastAPI/uvicorn in-process), not a mock.

Checks the integration contract end to end: the API serves the PWA, risk cards computed by the
engine render with the server's texts, the engine's label catalogue (/api/v1/i18n/{lang}) is merged
so no raw i18n keys appear (also in the "Why?" drawer), the user's price/cost overrides are applied
by the engine, and a scouting observation from the outbox is stored by the API (SQLite).

Offline start with the API as the server (regression of defect D1): the risk card and the start URL
are reloaded while the API process is stopped and the browser is offline; the service worker must
serve the whole app shell (before the fix the API's CORS middleware sent ``Vary: Origin`` with the
static files and the worker answered HTTP 504 for ``src/app.js``, the page stayed on "Loading...").

Marked ``network``: the engine needs weather data (Open-Meteo/ERA5). It runs offline when the
on-disk cache (config.CACHE_DIR) already holds the data; otherwise it is skipped with a reason.
"""
from __future__ import annotations

import json
import re
import socket
import threading
import time
import urllib.request

import pytest

from agroduet.models import Observation, RiskCard

pytestmark = [pytest.mark.slow, pytest.mark.network]
sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

from test_pwa_offline import (CACHED, MOBILE, RAW_KEY, assert_no_app_errors, open_page, wait_for,  # noqa: E402
                              wait_for_service_worker)

FIELD, DAY = "dlg-ww-01", "2024-05-20"
PRICES = """(() => { const k = 'agroduet.settings.v1';
  const s = JSON.parse(localStorage.getItem(k) || '{}'); s.price = 250; s.cost = 50;
  localStorage.setItem(k, JSON.stringify(s)); })();"""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _get_json(url: str, timeout: float = 180.0):
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read())


class LiveApi:
    """The real FastAPI app served by uvicorn in a daemon thread; ``stop()`` closes the port (a real
    network failure for the browser, as in T4 where the API process is stopped)."""

    def __init__(self, app, port: int) -> None:
        uvicorn = pytest.importorskip("uvicorn")
        self.base = f"http://127.0.0.1:{port}/"
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                                    lifespan="off"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        for _ in range(150):
            if self.server.started:
                break
            time.sleep(0.1)

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)


@pytest.fixture()
def live_api(tmp_path, monkeypatch):
    """The real FastAPI app (temporary SQLite, the real pwa/ folder) on a free localhost port."""
    pytest.importorskip("uvicorn")
    monkeypatch.delenv("AGRODUET_EDGE_TOKEN", raising=False)
    monkeypatch.setenv("AGRODUET_EDGE_AUTH", "off")   # lab opt-out: the test reads GET /observations back
    try:
        from agroduet.api.main import create_app
    except Exception as exc:  # the API package is developed in parallel
        pytest.skip(f"agroduet.api.main not importable: {exc}")
    api = LiveApi(create_app(db_path=tmp_path / "api.db"), _free_port())
    yield api
    api.stop()


@pytest.fixture()
def real_api(live_api):
    """(base URL, English risk card of FIELD on DAY) of the running real API; skipped without weather data."""
    base = live_api.base
    try:
        card = RiskCard.model_validate(_get_json(f"{base}api/v1/fields/{FIELD}/riskcard?date={DAY}&lang=en"))
    except Exception as exc:
        live_api.stop()
        pytest.skip(f"the engine could not compute a risk card (no cached weather data and no network?): {exc}")
    return base, card


def test_pwa_with_real_api(browser, real_api):
    base, card_en = real_api
    context, page, errors = open_page(browser, MOBILE)
    try:
        # risk card from the engine, rendered with the server's own texts
        page.goto(f"{base}#/field/{FIELD}?date={DAY}")
        expect(page.get_by_test_id("risk-card")).to_be_visible(timeout=60_000)
        expect(page.get_by_test_id("banner-mock")).to_have_count(0)            # real data: no mock banner
        if card_en.mode == "replay":
            expect(page.get_by_test_id("replay-badge")).to_be_visible()
        expect(page.get_by_test_id("disease-row")).to_have_count(len(card_en.diseases))
        expect(page.get_by_test_id("growth-stage")).to_contain_text(f"Z{card_en.growth_stage.zadoks}")
        recs = sorted(card_en.recommendations, key=lambda r: (r.priority, -r.confidence))
        if recs:
            expect(page.get_by_test_id("recommendation").first).to_contain_text(recs[0].explanation.text)
            page.locator('[data-testid="recommendation"] [data-testid="why-button"]').first.click()
            dialog = page.get_by_test_id("why-dialog")
            expect(dialog).to_have_attribute("open", "")
            drawer_text = dialog.inner_text()
            assert not RAW_KEY.findall(drawer_text), RAW_KEY.findall(drawer_text)   # engine labels merged
            assert not re.search(r"\blimit\.[a-z_]+", drawer_text)
            page.keyboard.press("Escape")
        main_text = page.locator("main").inner_text()
        assert not RAW_KEY.findall(main_text), RAW_KEY.findall(main_text)

        # language switch: texts rendered by the server in Lithuanian
        page.goto(f"{base}#/settings")
        page.get_by_test_id("lang-select").select_option("lt")
        page.goto(f"{base}#/field/{FIELD}?date={DAY}")
        card_lt = RiskCard.model_validate(_get_json(f"{base}api/v1/fields/{FIELD}/riskcard?date={DAY}&lang=lt"))
        recs_lt = sorted(card_lt.recommendations, key=lambda r: (r.priority, -r.confidence))
        if recs_lt:
            expect(page.get_by_test_id("recommendation").first).to_contain_text(recs_lt[0].explanation.text, timeout=60_000)
        assert not RAW_KEY.findall(page.locator("main").inner_text())

        # scouting observation -> outbox -> real API (idempotent on client_id, stored in SQLite)
        wait_for_service_worker(page)
        page.goto(f"{base}#/scout/{FIELD}")
        page.get_by_test_id("scout-kind").select_option("disease")
        page.get_by_test_id("scout-disease").select_option("brown_rust")
        page.get_by_test_id("scout-severity-2").check()
        page.get_by_test_id("scout-submit").click()
        expect(page.get_by_test_id("outbox-chip")).to_be_hidden(timeout=30_000)
        stored = wait_for(page, lambda: _get_json(f"{base}api/v1/observations?field_id={FIELD}"), "observation stored by the API")
        obs = Observation.model_validate(stored[0])
        assert (obs.kind, obs.disease, obs.severity) == ("disease", "brown_rust", 2)
        assert_no_app_errors(errors)
    finally:
        context.close()


def test_offline_reload_and_start_url_with_the_real_api(browser, live_api, real_api, screenshot_dir):
    """Regression D1, end to end (the T4 scenario): with the real API serving the PWA, the risk card and
    the start URL are reloaded while the API is stopped and the browser is offline. Before the fix the
    page stayed on "Loading..." because the service worker answered HTTP 504 for src/app.js (CORS
    ``Vary: Origin`` on static files + a cache lookup without ``ignoreVary``)."""
    base, _ = real_api
    req = urllib.request.Request(base + "src/app.js", headers={"Origin": base.rstrip("/")})
    with urllib.request.urlopen(req, timeout=30) as resp:          # as Chrome requests module scripts
        assert "origin" not in resp.headers.get("Vary", "").lower()
        assert resp.headers.get("Access-Control-Allow-Origin") is None
    context, page, errors = open_page(browser, MOBILE)
    sw_504: list[str] = []
    page.on("response", lambda r: sw_504.append(r.url) if r.status == 504 else None)
    try:
        # online: the start URL (field list with today's cards) and a risk card, saved by the worker
        page.goto(base + "#/")
        expect(page.get_by_test_id("field-card-level")).to_have_count(4, timeout=180_000)
        wait_for_service_worker(page)
        page.goto(f"{base}#/field/{FIELD}?date={DAY}")
        expect(page.get_by_test_id("risk-card")).to_be_visible(timeout=60_000)
        wait_for(page, lambda: page.evaluate(CACHED, f"{base}api/v1/fields/{FIELD}/riskcard?date={DAY}&lang=en"),
                 "risk card in the data cache")
        online_stage = page.get_by_test_id("growth-stage").inner_text().strip()

        # offline: the API stops (real network failure) and the browser goes offline
        live_api.stop()
        context.set_offline(True)
        page.reload()
        expect(page.get_by_test_id("risk-card")).to_be_visible(timeout=30_000)
        assert page.get_by_test_id("growth-stage").inner_text().strip() == online_stage
        expect(page.get_by_test_id("banner-network")).to_be_visible()
        page.screenshot(path=str(screenshot_dir / "pwa_real_api_mobile_offline_reload.png"))

        # the start URL loaded offline (installability: the app starts without network)
        page.goto(base + "#/")
        page.reload()
        expect(page.locator("main h1")).to_be_visible(timeout=30_000)
        expect(page.get_by_test_id("field-card-level")).to_have_count(4, timeout=30_000)
        assert sw_504 == [], f"service worker answered 504 for {sw_504}"
        assert_no_app_errors(errors)
    finally:
        context.close()


def test_real_api_screenshots(browser, real_api, screenshot_dir):
    """validation/results/screenshots/pwa_real_api_*.png: the PWA showing risk cards computed by the
    engine (replay dates, ERA5 via Open-Meteo, uncalibrated TRL-4 heuristics), not mock data."""
    base, _ = real_api
    shots = []
    for options, name, field, day, testid in (
        (MOBILE, "mobile_drought_2018", "dlg-ww-01", "2018-06-20", "panel-overall"),
        # 2018-06-21: first day after 2018-06-14 on which the irrigated plot gets an irrigation advice
        # (water balance with the assumed earlier applications, review fix 2026-11-30)
        (MOBILE, "mobile_irrigation_2018", "dlg-ww-02-irr", "2018-06-21", "panel-recs"),
        ({"viewport": {"width": 1280, "height": 800}, "device_scale_factor": 1}, "desktop_field_view_2024", FIELD, DAY, None),
    ):
        context, page, errors = open_page(browser, options)
        try:
            page.goto(f"{base}#/field/{field}?date={day}")
            expect(page.get_by_test_id("risk-card")).to_be_visible(timeout=60_000)
            page.wait_for_selector(".leaflet-interactive")
            if testid:
                page.get_by_test_id(testid).first.evaluate("(el) => el.scrollIntoView({block: 'start'})")
            page.wait_for_timeout(400)
            path = screenshot_dir / f"pwa_real_api_{name}.png"
            page.screenshot(path=str(path))
            shots.append(path)
            assert_no_app_errors(errors)
        finally:
            context.close()
    assert all(p.stat().st_size > 20_000 for p in shots)


def test_real_api_applies_user_prices(browser, real_api):
    base, card_en = real_api
    if not any(r.economic for r in card_en.recommendations):
        pytest.skip("this risk card has no fungicide economics to recalculate")
    context, page, errors = open_page(browser, MOBILE)
    context.add_init_script(PRICES)
    try:
        page.goto(f"{base}#/field/{FIELD}?date={DAY}")
        econ = page.get_by_test_id("econ-box").first
        expect(econ).to_be_visible(timeout=60_000)
        expect(econ.get_by_test_id("econ-server-custom")).to_be_visible()   # engine used 250 EUR/t, 50 EUR/ha
        expect(page.get_by_test_id("econ-recalc")).to_have_count(0)
        custom = RiskCard.model_validate(_get_json(
            f"{base}api/v1/fields/{FIELD}/riskcard?date={DAY}&lang=en&price_eur_t=250&treatment_cost_eur_ha=50"))
        shown = next(r for r in sorted(custom.recommendations, key=lambda r: (r.priority, -r.confidence)) if r.economic)
        expect(econ.get_by_test_id("decision")).to_have_attribute("data-decision", shown.economic.decision)
        assert_no_app_errors(errors)
    finally:
        context.close()
