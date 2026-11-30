<!-- SPDX-License-Identifier: Apache-2.0 -->
# AgroDuet PWA (Tier C) – lab prototype v0.1 (TRL 4)

Offline-first Progressive Web App that shows **one field-level risk card**: growth stage, drought
class with 7-day outlook, disease risk bars, and prioritised recommendations with an economic check
and a "Why?" drawer (drivers, data provenance, limitations). Vanilla ES modules, **no build step,
no CDN at runtime**, no external fonts. Languages: EN, DE, LT, EL.

Every risk card carries a permanent notice: the parameters are uncalibrated heuristics and the outputs
are not validated decisions; do not use them to manage a crop.

> **Defect D1, fixed after the lab validation** ([validation report](../validation/VALIDATION_REPORT.md#8-defects-and-open-issues-status-at-2026-11-30)):
> in T4, an offline (re)start of the app failed when the AgroDuet **API** served the PWA (the page stayed on
> "Loading..."), because the API added `Vary: Origin` to static files and `sw.js` looked up the shell cache
> without `ignoreVary`. Since the fix the service worker ignores `Vary` for the app shell (cache version
> `0.1.0-20261130.4`) and the API applies CORS to `/api/*` only. The development server now sends
> `Vary: Origin` with static files, so the offline test covers this case, and `tests/test_pwa_real_api.py`
> reloads the risk card and the start URL offline with the real API. In the T4 re-run after the fix, with the
> API serving the PWA, the saved card rendered 0.11 s after an offline reload and the start URL loaded offline
> in 0.18 s.

## Run it

| Mode | Command (from `prototype/`) | Open |
|---|---|---|
| Without the API: mock data | `.venv/Scripts/python.exe pwa/dev_server.py --port 8765` | http://127.0.0.1:8765/?mock=1 |
| With the real API (FastAPI serves the app shell of `pwa/` at `/`, gzip-compressed, with `Cache-Control`) | `.venv/Scripts/python.exe -m uvicorn agroduet.api.main:app --port 8000` | http://127.0.0.1:8000/ |
| Plain static server | `.venv/Scripts/python.exe -m http.server 8765 -d pwa` | http://127.0.0.1:8765/?mock=1 (POSTs are not accepted: observations stay in the outbox) |

Service workers need a secure context: `localhost`/`127.0.0.1` or HTTPS.
`pwa/dev_server.py` is a standard-library `http.server` that also emulates the read endpoints from
`pwa/mock/` and implements `POST /api/v1/observations` in memory (validated with
`agroduet.models.Observation`, idempotent on `client_id`). It is a development and test tool, not the API.
The API serves only the app shell (`index.html`, `styles.css`, `manifest.webmanifest`, `sw.js`, `src/`,
`i18n/`, `icons/`, `vendor/`, `mock/`), never `tests/`, `tools/` or `dev_server.py`.

## Screens

Field list (traffic light, crop, growth stage, drought class) → field view (Leaflet map: the vector
field outline always; OSM tiles only after an explicit opt-in in Settings) → risk card → "Why?" drawer.
Scouting form (disease, severity 0–5, Zadoks, note, optional GPS) with an IndexedDB outbox. Settings:
language, grain price, fungicide cost, large text, high contrast, online map background (off by
default), delete saved data. A date picker replays historical dates; replay cards show **"Replay (historical)"**.

Each recommendation shows **"Data completeness … % (heuristic)"**: a heuristic for how complete the
input data are, not a calibrated probability that the advice is right (explained in the "Why?" drawer).
The field facts label the expected yield as an assumption.

## Offline design (`sw.js`)

* **App shell** precached at install into `agroduet-shell-<VERSION>`; old `agroduet-*` caches are
  deleted on activate. Bump `VERSION` in `sw.js` whenever a shell file changes.
* **Navigations**: network first (4 s timeout), cached `index.html` when offline.
* **Data** (`GET /api/v1/*`, and `mock/*` in mock mode): stale-while-revalidate in `agroduet-data-v1`.
  Stored responses carry `X-AgroDuet-Fetched-At`; cache hits carry `X-AgroDuet-Cache: hit`. The UI
  shows the age of saved data, and `offline_valid_until` of the card drives the "expired" banner.
  When a background revalidation stores *different* data, pages get `DATA_UPDATED` and re-render
  from the cache (or offer "Show" if the user is already interacting).
* **Today's card** is requested **without** a `date` (API mode): the server uses the field site's own
  date, and the URL - the cache key - is the same every day, so the saved card is found again the next
  morning offline (shown with a notice and the "expired" banner after `offline_valid_until`). If no copy
  of today's card is saved, the newest saved card of that field is shown instead, with a notice
  (`DataClient.getLiveRiskCard` / `newestSavedRiskCard` in `src/api.js`).
* **Outbox**: observations are written to IndexedDB first (`src/outbox-core.js`, shared by page and
  worker). They are sent at once when online, on the `online` event (the page asks the worker to
  replay), by **Background Sync** (`agroduet-outbox`, Chromium), and by a back-off timer. Delivery is
  at least once; the API deduplicates on `client_id`. Client errors (4xx) are marked "rejected" and kept.

## Data: API mode vs. mock mode

* **API mode** (default): `/api/v1/fields`, `/sites`, `/fields/{id}/riskcard?[date&]lang` and
  `POST /observations` (docs/CONTRACT.md). The server renders explanation texts. The PWA merges the
  engine's label catalogue (`GET /api/v1/i18n/{lang}`), so new driver or limitation keys get proper
  labels. The user's grain price and cost are sent as `price_eur_t` / `treatment_cost_eur_ha`, and
  the engine's result is shown unchanged (the engine then names only the fungicide efficacy as a default).
* **Mock mode** (`?mock=1`): files in `pwa/mock/`, generated by `pwa/tools/build_mock.py`, which
  builds every card as an `agroduet.models.RiskCard` (contract-valid by construction).
  **The mock numbers are illustrative, hand-chosen values for UI development. They are NOT model
  output, observations or validation results.** Every mock explanation carries
  `limitation.mock_data`; the app shows a "Demo mode: illustrative mock data" banner and a fixed
  **"MOCK DATA – not model output"** label that stays visible when the page is scrolled (also inside the
  "Why?" drawer). The required examples are a drought alert (dlg-ww-01, 2018-06-20) and high Septoria
  risk (dlg-ww-01, 2024-05-20). They intentionally differ from what the engine computes for those dates
  (in backtest S2 no day between 1 April and 31 July of the 35 DLG seasons 1991-2025 reached "alert",
  and the engine's class for 2018-06-20 is "warning"). In mock mode, price/cost overrides are recalculated on the device (`src/economics.js`) with
  the engine's decision rule: treat if net > +10 €/ha, do not treat if net < −10 €/ha, otherwise
  borderline (scout). A test keeps this rule equal to `agroduet.engine.fusion.DECISION_BAND_EUR_HA`.

## Accessibility, frugality, privacy

* WCAG 2.1 AA colour pairs (checked from the CSS tokens: text ≥ 4.5:1, bars/controls ≥ 3:1;
  high-contrast mode ≥ 7:1). Status is always shown as icon + text, never by colour alone. The
  high-contrast bars are striped.
* Touch targets ≥ 44 px, keyboard operable (skip link, native `<dialog>` with focus return), ARIA
  landmarks and labels, works at 360 px width without horizontal scrolling, `prefers-reduced-motion` respected.
* Automated accessibility scan (T4 of the validation report, last run after the defect fixes of 2026-11-30):
  axe-core 4.14.1, 10 scans (field list, risk card, "Why?" drawer; EN/DE; mobile/desktop) against the
  real API: 0 violations of any impact. The run before the defect fixes found 4 moderate
  (`landmark-unique`, defect D8); since the fix each economic box is named after its recommendation, e.g.
  "Economic check per hectare: Fungicide
  (Brown rust)" (browser test with axe-core's `landmark-unique` rule in EN/DE/LT/EL). No screen-reader user test.
* App shell 282,738 bytes (30 files incl. `sw.js`, budget < 300 kB; T4 of the last run) plus Leaflet 1.9.4
  (168,861 bytes). The API sends the text files gzip-compressed: the 37 app-shell files (the 36
  precached files plus `sw.js`) take 159,156 bytes on the wire instead of 451,599 bytes (T4).
* Strict Content-Security-Policy (`script-src 'self'`, no inline scripts or styles). Data is
  rendered via `textContent` only. Settings stay in `localStorage` on the device. GPS is opt-in per
  observation. **OSM tiles are off by default** (privacy by default): only after the user switches them
  on in Settings are map images loaded from tile.openstreetmap.org, which reveals the device's IP address
  and the viewed map area to the OpenStreetMap Foundation; they are never cached by the service worker.
  A test checks that a fresh profile requests no tile. For production, use a tile provider with an
  agreement (`TILE_URL` in `src/map.js` and `img-src` in the CSP).
* No EU emblem and no funding statement are displayed (checked by a test).

## Tests (`pwa/tests`, run from `prototype/`)

```
.venv/Scripts/python.exe -m pytest pwa/tests                 # all (42 tests)
.venv/Scripts/python.exe -m pytest pwa/tests -m "not slow"   # static/contract checks only
AGRODUET_OFFLINE=1 .venv/Scripts/python.exe -m pytest pwa/tests   # skips the real-API tests (network)
```

`pytest.ini` lists `pwa/tests` in `testpaths`, so a plain `.venv/Scripts/python.exe -m pytest` from
`prototype/` runs these tests together with the backend tests.

* `test_pwa_static.py` (fast, no browser): precache list complete; shell budget; SPDX headers; no
  external runtime URLs; no EU emblem or funding text; manifest and icon sizes; i18n key/placeholder
  parity in 4 languages and every contract enum translated; mock cards valid against `RiskCard`,
  labelled, internally consistent and reproducible from the builder; decision band and replay
  validity equal to the engine's; WCAG contrast; Leaflet SRI hashes; dev-server idempotency.
* `test_pwa_offline.py` (slow, Playwright with the **installed** Chrome, fallback Edge; development
  server, which sends `Vary: Origin` with static files as the API did before the fix of D1): the service
  worker registers; with the server
  **stopped** and the browser offline, a reload still renders the risk card from the cache; an
  observation submitted offline stays in the IndexedDB outbox (Background Sync tag registered); after
  restart + `set_offline(False)` it reaches the server exactly once. Also covers stale-while-revalidate
  in API mode (cache hit, background revalidation, changed data re-rendered), today's card on the next
  day while offline (saved card and newest-saved-card fallback, with the browser clock moved), no tile
  request from a fresh profile, 360 px layout / touch targets / labels / keyboard / no raw i18n keys,
  the four languages, price/cost overrides, the stale banner, and the screenshots.
* `test_pwa_real_api.py` (slow + network): the PWA against the real FastAPI app (uvicorn in-process).
  It checks engine-computed cards with server texts, merged engine labels, the engine applying user
  prices, an observation stored in the API's SQLite, and the offline reload of the risk card and the start URL
  with the API stopped (D1). It is skipped when no weather data is available.

Screenshots: the browser tests write them to a temporary folder; with `AGRODUET_WRITE_EVIDENCE=1` they
write the evidence images `validation/results/screenshots/pwa_*.png` instead. Mobile is 390×844 CSS px at
device scale 2 (the full-page capture `pwa_mobile_risk_card_full_page.png` at scale 1); desktop is
1280×800. `pwa_mobile_*` and `pwa_desktop_*` show **mock data**: every image
shows the fixed "MOCK DATA – not model output" label (asserted by the test before each shot).
`pwa_real_api_*` show risk cards computed by the engine for replay dates (ERA5 via Open-Meteo,
uncalibrated TRL-4 heuristics). The map background is switched off in all screenshots.

## Third-party

* Leaflet 1.9.4, BSD-2-Clause, © Volodymyr Agafonkin and CloudMade. It is vendored in `vendor/leaflet/`
  with its `LICENSE`, copied from `https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/`. The SHA-256
  hashes match the official SRI values (`leaflet.js` `sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo=`,
  `leaflet.css` `sha256-p4NxAoJBhIIN+hmNHrzRCf9tD/miZyoHS5obTRR9BMY=`).
* Map tiles (optional, opt-in): © OpenStreetMap contributors (attribution shown on the map).
* Icons: own drawings (`tools/make_icons.py`, `src/icons.js`).

## Known limitations

* The axe-core scan is automated and partial; no screen-reader user test yet.
* Browser tests run in Chromium-family browsers (Chrome/Edge). Firefox and Safari are not tested;
  Background Sync is Chromium-only, and other browsers rely on the `online` event and the retry timer.
* Playwright's offline emulation is combined with stopping the server, so the offline test does not
  depend on whether the emulation also covers service-worker fetches.
* The field geometries are the placeholder rectangles from `agroduet/config.py`.
