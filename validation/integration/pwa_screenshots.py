# SPDX-License-Identifier: Apache-2.0
"""Screenshots of the PWA running against the REAL AgroDuet API (no mock data).

Start the API first (from ``prototype/``)::

    .venv/Scripts/python.exe -m uvicorn agroduet.api.main:app --port 8000

then run ``.venv/Scripts/python.exe validation/integration/pwa_screenshots.py [--api http://127.0.0.1:8000]``.
Drives the INSTALLED Google Chrome (``channel="chrome"``, fallback Microsoft Edge) headless through the
Playwright Python package. For every view a mobile (390x844, device scale 2) and a desktop (1280x800)
screenshot is written to ``validation/results/screenshots/real_<viewport>_<view>.png``; the online map
background (OpenStreetMap tiles) is switched off, so only the field outline is drawn. A manifest
``real_screenshots.json`` records, per image, the URL, the UI language, whether raw i18n keys or console
errors were found on the page and the overall level / growth stage / drought class shown.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
OUT_DIR = ROOT / "validation" / "results" / "screenshots"
MOBILE = {"viewport": {"width": 390, "height": 844}, "device_scale_factor": 2, "is_mobile": True, "has_touch": True}
DESKTOP = {"viewport": {"width": 1280, "height": 800}, "device_scale_factor": 1}
SETTINGS = """((lang) => { try { const k = 'agroduet.settings.v1';
  const s = JSON.parse(localStorage.getItem(k) || '{}'); s.tiles = false; s.lang = lang;
  localStorage.setItem(k, JSON.stringify(s)); } catch (e) {} })"""
RAW_KEY = re.compile(r"\b(?:driver|limitation|limit|gs|rec|disease|kind|decision|source|outlook|drought|econ|why|card|field)"
                     r"\.[a-z0-9_]+\b")
# (name, hash route, UI language, what to capture)
VIEWS: tuple[tuple[str, str, str, str], ...] = (
    ("field_list", "#/", "en", "list"),
    ("card_dlg-ww-01_2018-06-20", "#/field/dlg-ww-01?date=2018-06-20", "en", "card"),
    ("card_dlg-ww-01_2024-05-20_why", "#/field/dlg-ww-01?date=2024-05-20", "en", "why"),
    ("de_card_dlg-ww-01_2024-05-20", "#/field/dlg-ww-01?date=2024-05-20", "de", "card"),
    ("de_field_list", "#/", "de", "list"),
    ("lt_card_dlg-ww-02-irr_2018-06-20", "#/field/dlg-ww-02-irr?date=2018-06-20", "lt", "card"),
    ("lt_field_list", "#/", "lt", "list"),
)


def launch(pw: Any) -> Any:
    errors = []
    for channel in ("chrome", "msedge"):
        try:
            return pw.chromium.launch(channel=channel, headless=True)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{channel}: {exc}")
    raise SystemExit("no installed Chrome or Edge could be launched: " + " | ".join(errors))


def capture(browser: Any, api: str, viewport_name: str, options: dict, view: tuple[str, str, str, str]) -> dict:
    from playwright.sync_api import expect

    name, route, lang, what = view
    context = browser.new_context(**options)
    context.add_init_script(f"{SETTINGS}({json.dumps(lang)});")
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(f"pageerror: {exc}"))
    page.on("console", lambda msg: errors.append(f"console.{msg.type}: {msg.text}") if msg.type == "error" else None)
    info: dict[str, Any] = {"file": f"real_{viewport_name}_{name}.png", "url": api.rstrip("/") + "/" + route,
                            "lang": lang, "viewport": options["viewport"],
                            "device_scale_factor": options["device_scale_factor"]}
    try:
        page.goto(info["url"])
        if what == "list":
            expect(page.get_by_test_id("field-card")).to_have_count(4, timeout=120_000)
            # every card has finished loading (level badge rendered, no "Loading..." placeholder left)
            expect(page.get_by_test_id("field-card-level")).to_have_count(4, timeout=180_000)
            expect(page.locator('.fc-level [aria-busy="true"]')).to_have_count(0, timeout=30_000)
            info["levels"] = page.locator('[data-testid="field-card"]').evaluate_all(
                "els => els.map(e => [e.dataset.fieldId, e.querySelector('[data-testid=field-card-level]')"
                "?.dataset.level, e.querySelector('.fc-drought')?.innerText.trim()])")
        else:
            expect(page.get_by_test_id("risk-card")).to_be_visible(timeout=180_000)
            page.wait_for_selector(".leaflet-interactive", timeout=30_000)
            info["growth_stage"] = page.get_by_test_id("growth-stage").inner_text().strip()
        if what == "why":
            page.locator('[data-testid="recommendation"] [data-testid="why-button"]').first.click()
            dialog = page.get_by_test_id("why-dialog")
            expect(dialog).to_have_attribute("open", "")
            info["why_dialog_raw_keys"] = sorted(set(RAW_KEY.findall(dialog.inner_text())))
        page.wait_for_timeout(500)
        text = page.locator("body").inner_text()
        info["html_lang"] = page.evaluate("document.documentElement.lang")
        info["raw_i18n_keys_on_page"] = sorted(set(RAW_KEY.findall(text)))
        info["mock_banner"] = page.get_by_test_id("banner-mock").count() > 0
        page.screenshot(path=str(OUT_DIR / info["file"]), full_page=(what == "card"))
        info["bytes"] = (OUT_DIR / info["file"]).stat().st_size
    finally:
        info["console_errors"] = [e for e in errors if "Failed to load resource" not in e]
        context.close()
    return info


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PWA screenshots against the real API")
    parser.add_argument("--api", default="http://127.0.0.1:8000")
    args = parser.parse_args(argv)
    from playwright.sync_api import sync_playwright

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    shots: list[dict] = []
    with sync_playwright() as pw:
        browser = launch(pw)
        version = browser.version
        for view in VIEWS:
            for vp_name, options in (("mobile", MOBILE), ("desktop", DESKTOP)):
                shots.append(capture(browser, args.api, vp_name, options, view))
                print(shots[-1]["file"], shots[-1].get("bytes"), "raw keys:", shots[-1]["raw_i18n_keys_on_page"],
                      "errors:", shots[-1]["console_errors"])
        browser.close()
    manifest = {"generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(), "api": args.api,
                "browser": version, "note": "PWA served by the real AgroDuet API; risk cards computed by the engine "
                "(replay dates use ERA5 reanalysis and the perfect-forecast assumption); map tiles off.",
                "screenshots": shots}
    (OUT_DIR / "real_screenshots.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
                                                  encoding="utf-8")
    bad = [s["file"] for s in shots if s["raw_i18n_keys_on_page"] or s["console_errors"] or s["mock_banner"]
           or s.get("why_dialog_raw_keys")]
    print("problems:", bad)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
