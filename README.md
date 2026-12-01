<!-- SPDX-License-Identifier: Apache-2.0 -->
# AgroDuet

**Offline-first, explainable decision support for cereal farms that fuses drought early warning and disease
risk into one field-level risk card with economically checked actions.**

> **Status: lab prototype v0.1.0, TRL 4 ("technology validated in lab"), 30 November 2026.**
> All agronomic and economic parameters are uncalibrated heuristics, and replay cards are computed from
> reanalysis weather. The outputs are not validated decisions; do not use them to manage a crop.
> Defects D1-D3 and D5-D8 found in the lab validation
> ([Section 8](validation/VALIDATION_REPORT.md#8-defects-and-open-issues-status-at-2026-11-30)), among them D1
> (the PWA could not start offline when the AgroDuet API served it), were fixed afterwards, each with a
> regression test ([CHANGELOG.md](CHANGELOG.md)), and the lab validation was re-run after the fixes; D4 is
> still open. D10, a stray "null" on the field list, was found and fixed on 2026-12-01.
> Lab evidence: [validation/VALIDATION_REPORT.md](validation/VALIDATION_REPORT.md).

AgroDuet is developed independently by MB Synergius Lab. It is not part of, or endorsed by, the NOSTRADAMUS
project. It uses public NOSTRADAMUS interfaces (Data Cube STAC catalogues) and is built to consume NOSTRADAMUS
module outputs (M1 drought, M4 disease risk) and IoT Observatory data once access is granted.

---

## What AgroDuet does

For each cereal field (winter wheat, winter barley) and day, AgroDuet produces one **risk card**:

* **Growth stage** (Zadoks/BBCH) from a photo-vernal-thermal time model calibrated on DWD phenology stations
  near Bernburg.
* **Drought status** with a 7-day outlook. AgroDuet uses the NOSTRADAMUS M1 Combined Drought Indicator class
  when it is provided; until then it computes its own indicators: SPI-1 and SPI-3, root-zone soil-moisture
  percentile, Sentinel-2 NDVI anomaly and an FAO-56 bucket water balance, classified with the European Drought
  Observatory's CDI decision table.
* **Disease risk** (0-1, low/moderate/high, plus a 3-day forecast) for septoria leaf blotch, yellow rust,
  brown rust, powdery mildew and Fusarium head blight (wheat), and net blotch (barley). NOSTRADAMUS M4 scores
  replace AgroDuet's transparent infection-condition rules when they are provided. AgroDuet consumes M4
  outputs only; it does not re-implement the M4 models.
* **Prioritised actions with an economic check:**
  * fungicide: treat / do not treat / borderline (then scout). The avoidable loss is the expected yield
    loss without treatment x fungicide efficacy x grain price, and the expected loss is a share of the
    attainable yield. "Treat" if the avoidable loss exceeds the treatment cost by more than 10 EUR/ha,
    "do not treat" if it falls short by more than 10 EUR/ha, "borderline" in between.
    **Drought lowers the attainable yield and with it the net benefit of every fungicide decision.** This
    cross-domain link is the core idea of AgroDuet. How much it matters is shown by a replay search over
    1,564 cards of the two rain-fed DLG fields (1992-2025): the drought adjustment changed 41 of 7,038 fungicide
    decisions (0.6 %), each by one step (treat → borderline or borderline → do not treat), and lowered a net
    benefit by at most 43.9 EUR/ha (uncalibrated heuristics; Section 7.1 of the validation report);
  * irrigation amount and timing on irrigated plots (FAO-56 readily available water; at most 30 mm per
    application and one advice per 3 days, heuristics; applied irrigation cannot be logged yet, so the water
    balance assumes that earlier advice was followed);
  * delay nitrogen top-dressing when the topsoil is dry and no rain is forecast;
  * scouting prompts for diseases and drought symptoms.
* **"Why?" drawer:** the drivers behind each score, the data sources with provenance and age, the
  limitations of the models, and a data-completeness value (a heuristic, not a calibrated probability).
  Texts in English, German, Lithuanian and Greek. Every card shows a permanent lab-prototype notice.

Historical dates can be **replayed** (lab validation and demos): observed weather then stands in for the
forecast, and the card is marked "Replay (historical)".

## Features

| Area | What v0.1.0 contains |
|---|---|
| Tier A - edge node (`agroduet/edge/`) | Persistent ring buffer (SQLite WAL, default capacity 100,000 readings, oldest-first drop with a counter); local alerts without the cloud (infection conditions, critical soil moisture, frost, heat stress); transports: HTTP with optional gzip, MQTT QoS 1 (TLS option; credentials never sent unencrypted to remote hosts), NOSTRADAMUS IoT Observatory SDK; at-least-once delivery, idempotent on `event_id`; simulator CLI with outages, restarts and lost confirmations |
| Tier B - cloud logic and API (`agroduet/`) | Weather access with an on-disk cache (ERA5 / ERA5-Land and forecasts via Open-Meteo); drought indicators; phenology; disease rules; M1 and M4 raster adapters; Sentinel-2 NDVI from the NOSTRADAMUS Data Cube (STAC discovery and signed COG range reads; `datacube` backend for Cube-in-a-Box); fusion and economics engine; explanations in four languages; FastAPI REST API with OpenAPI 3.1 at `/docs`; SQLite store for edge events, alerts and scouting observations |
| Tier C - PWA (`pwa/`) | Vanilla ES modules, no build step, no CDN at runtime; field list, map (Leaflet), risk card, "Why?" drawer, date picker for replay, scouting form with an IndexedDB outbox, settings (language, grain price, treatment cost, large text, high contrast, opt-in map background); service worker with app-shell cache and stale-while-revalidate data cache; works at 360 px width |
| Validation (`validation/`) | Scientific checks S1-S6, technical checks T1-T6, integration scripts; every number is written to an evidence file |

## Screenshots

The PWA served by the real API. Cards are computed by the engine (replays use ERA5 reanalysis and
uncalibrated heuristics). More in `validation/results/screenshots/`.

<p>
<img src="validation/results/screenshots/real_mobile_field_list.png" width="230" alt="Field list on 2026-11-30">
<img src="validation/results/screenshots/pwa_real_api_mobile_drought_2018.png" width="230" alt="Risk card of the 2018 drought replay">
<img src="validation/results/screenshots/pwa_real_api_mobile_irrigation_2018.png" width="230" alt="Irrigation advice on the irrigated plot, 2018 replay">
</p>
<p>
<img src="validation/results/screenshots/real_desktop_card_dlg-ww-01_2024-05-20_why.png" width="700" alt="Why drawer of a fungicide recommendation">
</p>

*Field list for 30 Nov 2026; winter-wheat card for 20 June 2018 (replay, drought class "warning");
recommendations for the irrigated plot on 21 June 2018 (one capped irrigation application); "Why?" drawer of a
fungicide recommendation for 20 May 2024. Every card carries the lab-prototype notice. Full-page captures in German and Lithuanian: `validation/results/screenshots/real_*_de_*` and
`real_*_lt_*`.*

## Architecture

AgroDuet maps onto the three NOSTRADAMUS functional tiers (Annex 1.1, Section 3.1):

```mermaid
flowchart LR
  subgraph A["Tier A - App-Edge (field, Raspberry-Pi-class)"]
    S[Sensors] --> N[EdgeNode: QC, local alert rules]
    N --> B[(Ring buffer SQLite)]
  end
  subgraph B2["Tier B - App-Logic (cloud, Python)"]
    API[FastAPI REST API] --> E[Fusion engine: drought x disease x economics]
    E --> D1[Drought indicators / M1 adapter]
    E --> D2[Phenology + disease rules / M4 adapter]
    E --> EO[EO backends: STAC + COG / dc.load]
    API --> DB[(SQLite store)]
  end
  subgraph C["Tier C - App-GUI"]
    PWA[Offline-first PWA] --> SW[Service worker + IndexedDB outbox]
  end
  B -- "HTTP gzip / MQTT / IoTO SDK, at least once" --> API
  B -. "IoT Observatory (planned)" .-> IOTO[(NOSTRADAMUS IoTO)]
  EO --> STAC[(NOSTRADAMUS Data Cube STAC)]
  D1 -.-> M1[(M1 outputs, when available)]
  D2 -.-> M4[(M4 outputs, when available)]
  E --> WX[(Open-Meteo ERA5 / forecast)]
  PWA -- "REST /api/v1" --> API
```

Edge events reach the API's store and the cloud re-evaluation of edge alerts only: **risk cards and the PWA do
not use edge or IoT Observatory data yet** (planned for Sprint 3), and the PWA has no edge-alert view.

Details, data flows, the edge-cloud sync sequence and the edge vs cloud vs mixed trade-offs:
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). Module contract and API table: [docs/CONTRACT.md](docs/CONTRACT.md).

## Repository layout

```
agroduet/            Python package (Tier A edge code and Tier B logic + API)
  api/               FastAPI app and SQLite store
  data/              weather (Open-Meteo), STAC / EO backends, IoT Observatory adapter
  disease/           phenology, disease rules, M4 adapter
  drought/           SPI, soil-moisture percentile, NDVI anomaly, water balance, CDI classes
  edge/              ring buffer, edge node, local rules, transports, simulator
  engine/            fusion and economics engine, explanations, time series
  i18n/              EN / DE / LT / EL text catalogues
  config.py          sites, demo fields, endpoints, economic defaults (env-configurable)
  models.py          shared pydantic models (RiskCard, EdgeEvent, ...)
pwa/                 Progressive Web App (Tier C), see pwa/README.md
tests/               pytest suite and offline fixtures (tests/fixtures/)
validation/          validation scripts and evidence (results/), VALIDATION_REPORT.md
docs/                ARCHITECTURE, CONTRACT, DATA_DICTIONARY, DEPLOYMENT, NOSTRADAMUS_INTEGRATION
Dockerfile           API + PWA container image (written, not yet built; see docs/DEPLOYMENT.md)
```

## Quick start

Requirements: Python 3.12 or newer (v0.1.0 was tested with CPython 3.14.3 on Windows 11 only), `git` (one
dependency, the NOSTRADAMUS IoT Observatory SDK, is installed from GitHub), and network access for the first
installation. The PWA browser tests need an installed Google Chrome or Microsoft Edge; they are skipped
otherwise. The Linux commands below are the standard equivalents and were not run for v0.1.0.

**Windows (PowerShell), from the repository root:**

```powershell
py -3 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt -c constraints.txt
.venv\Scripts\python.exe -m pytest -q
.venv\Scripts\python.exe -m uvicorn agroduet.api.main:app --port 8000
```

**Linux (bash), from the repository root:**

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt -c constraints.txt
.venv/bin/python -m pytest -q
.venv/bin/python -m uvicorn agroduet.api.main:app --port 8000
```

`requirements.txt` gives minimum versions (not tested at these bounds); `constraints.txt` pins the exact versions
the v0.1.0 tests ran with, and the NOSTRADAMUS IoT Observatory SDK is pinned to its tested commit.

Then open **http://127.0.0.1:8000** (the PWA) or http://127.0.0.1:8000/docs (OpenAPI). Service workers need
`localhost`, `127.0.0.1` or HTTPS.

* **Without network:** set `AGRODUET_OFFLINE=1` (PowerShell: `$env:AGRODUET_OFFLINE = "1"`) before running
  pytest or uvicorn. The tests then skip the 11 network tests. The API then serves replay cards from the
  committed fixtures, for example 2018-06-20 and 2024-05-20 (dlg-ww-01), 2024-04-25 (dlg-wb-01) and
  2025-02-20 (ach-wb-01); pick the date in the field list. Live cards for today answer HTTP 503 offline.
  (Checked on 2026-11-30 with an empty cache directory.)
* **First live card per site:** the engine downloads the ERA5 history since 1991 from Open-Meteo (one throttled
  request per year), which takes minutes; later cards use the cache in `.cache/`.
* **PWA without the API (mock data):** run `pwa/dev_server.py --port 8765` with the virtual environment's
  Python, then open http://127.0.0.1:8765/?mock=1. Mock cards are illustrative values, not model output; they are
  marked by a banner and a fixed "MOCK DATA" label.
* **Edge uploads and the observation listing** need a token: start the API and the edge node with the same
  `AGRODUET_EDGE_TOKEN`, or start the API with `AGRODUET_EDGE_AUTH=off` for a local lab run.

## Edge simulator (Tier A)

The edge node runs as a CLI that simulates (or replays from ERA5) a 12-channel sensor stream through the real
edge code. Start the API first (with `AGRODUET_EDGE_TOKEN` set for both processes, or with
`AGRODUET_EDGE_AUTH=off` for a local lab run), then:

```bash
# 72 h with an uplink outage from hour 24 to 60, HTTP with gzip, result summary to a JSON file
python -m agroduet.edge.node --simulate --hours 72 --outage 24-60 --api http://127.0.0.1:8000 --gzip --out edge_run.json

# the same with a process restart at hour 42 and 15 % lost confirmations
python -m agroduet.edge.node --simulate --hours 72 --outage 24-60 --restart-at 42 --ack-loss-rate 0.15 --api http://127.0.0.1:8000

# MQTT instead of HTTP (QoS 1, topic agroduet/{device_id}/events); --mqtt-tls for a remote broker
python -m agroduet.edge.node --simulate --mqtt localhost:1883

# buffer statistics of a persistent buffer file
python -m agroduet.edge.node --status --db edge_buffer.db
```

`--ioto` sends to the NOSTRADAMUS IoT Observatory and needs the `NOSTRADAMUS_IOTO_*` variables below.
`python -m agroduet.edge.node --help` lists all options.

## Configuration

All endpoints, keys and defaults come from environment variables; nothing secret is stored in the code.

| Variable | Default | Purpose |
|---|---|---|
| `AGRODUET_OFFLINE` | `0` | `1` = never use the network; read the on-disk cache, then `tests/fixtures/` |
| `AGRODUET_CACHE_DIR` | `.cache` | Download cache (weather, STAC, EO scenes) |
| `AGRODUET_DB_PATH` | `<cache>/agroduet.db` | SQLite store of the API |
| `AGRODUET_PWA_DIR` | `pwa/` | Static PWA folder served at `/` |
| `AGRODUET_CORS_ORIGINS` | (empty) | Extra allowed CORS origins for `/api/*` (the only paths with CORS headers); localhost is always allowed |
| `AGRODUET_EDGE_TOKEN` | (empty) | Bearer token for `POST /api/v1/edge/*` and `GET /api/v1/observations`; the edge HTTP transport sends it (only over https or to localhost). Without it these endpoints are closed (HTTP 403) |
| `AGRODUET_EDGE_AUTH` | (empty) | `off` opens the token-protected endpoints when no token is set (local lab use only) |
| `AGRODUET_RATE_LIMIT_PER_MIN` | `60` | Requests per minute and client for `POST /api/v1/observations` and `GET /api/v1/eo/scenes` (0 = off) |
| `AGRODUET_API_DOCS` | `on` | `off` disables the Swagger UI at `/docs` (`/openapi.json` stays) |
| `AGRODUET_STAC_CACHE_MAX_FILES`, `AGRODUET_STAC_CACHE_MAX_MB` | `10000`, `1024` | Cap of the STAC disk cache per host (oldest files deleted first) |
| `AGRODUET_EDGE_DEVICE_CROPS` | (empty) | `device=crop,...` for the cloud re-evaluation of edge alerts (else: crop of the nearest demo field, a heuristic) |
| `AGRODUET_RISKCARD_EO` | `0` | `1` = risk cards may read new Sentinel-2 scenes live (slow); default: NDVI cache or committed fixture only |
| `AGRODUET_M1_TEMPLATE`, `AGRODUET_M4_TEMPLATE` | (empty) | Path or URL templates of M1 CDI and M4 disease-risk rasters, e.g. `/data/m4/{disease}_{yyyymmdd}.tif` |
| `OPEN_METEO_ARCHIVE_URL`, `OPEN_METEO_FORECAST_URL` | Open-Meteo public API | Weather endpoints |
| `AGRODUET_OPEN_METEO_MODEL` / `AGRODUET_OPEN_METEO_FORECAST_MODEL` | `era5_seamless` / `best_match` | Open-Meteo models for history / forecast |
| `AGRODUET_HTTP_TIMEOUT_S`, `AGRODUET_OPEN_METEO_CALLS_PER_MIN`, `AGRODUET_FORECAST_TTL_H`, `AGRODUET_RECENT_YEAR_TTL_H` | `90`, `400`, `3`, `12` | Weather client timeout, rate limit and cache lifetimes |
| `NOSTRADAMUS_DC_STAC_DE` / `_CY` / `_CH` / `_SI` / `_RS` | `https://<country>-dc.nostradamus-platform.eu/explorer/stac` | Data Cube STAC endpoints |
| `AGRODUET_HTTP_USER_AGENT` | (library default) | User agent of the STAC client |
| `NOSTRADAMUS_IOTO_URL`, `NOSTRADAMUS_IOTO_PROJECT_ID`, `NOSTRADAMUS_IOTO_COLLECTION_ID` | (empty) | IoT Observatory API origin, project and collection |
| `NOSTRADAMUS_IOTO_WRITE_KEY`, `_READ_KEY`, `_MASTER_KEY` (or one `NOSTRADAMUS_IOTO_API_KEY`) | (empty) | IoT Observatory keys, issued at onboarding; never commit them |
| `AGRODUET_API_URL` | `http://127.0.0.1:8000` | API origin used by the edge HTTP transport |
| `AGRODUET_MQTT_HOST`, `AGRODUET_MQTT_PORT`, `AGRODUET_MQTT_USERNAME`, `AGRODUET_MQTT_PASSWORD` | `localhost`, `1883` | MQTT broker of the edge transport; credentials are sent only with TLS or to localhost |
| `AGRODUET_MQTT_TLS`, `AGRODUET_MQTT_CA` | `0`, (empty) | MQTT over TLS (`--mqtt-tls`), optional CA bundle of a private broker CA (`--mqtt-ca`) |
| `AGRODUET_ALLOW_INSECURE_CREDENTIALS` | `0` | `1` allows edge credentials over unencrypted links to other hosts (closed lab networks only) |
| `PRICE_WHEAT_EUR_T`, `PRICE_BARLEY_EUR_T`, `PRICE_MAIZE_EUR_T` | `210`, `190`, `190` | Default grain prices (assumptions; users can override them per request and in the PWA) |
| `FUNGICIDE_COST_EUR_HA`, `APPLICATION_COST_EUR_HA`, `FUNGICIDE_EFFICACY` | `45`, `15`, `0.70` | Default treatment cost per pass and share of loss avoided (assumptions) |

The demo-field parameters in `agroduet/config.py` are **assumptions** too, not measured or farm-reported values:
expected yields in a normal season of 9.0 / 9.5 / 8.0 / 2.8 t/ha (dlg-ww-01 / dlg-ww-02-irr / dlg-wb-01 /
ach-wb-01; above the official district averages of recent years) and the field capacity of the Cyprus field
(150 mm). Every avoidable loss in EUR/ha scales linearly with the expected yield, and every card with an economic
check names it as a limitation (`limit.expected_yield_assumption`). DLG / ARI-ECoE records replace them from
Sprint 1.

## Data sources and licences

| Data | Used for | Licence / terms |
|---|---|---|
| ERA5 / ERA5-Land reanalysis and weather forecasts via [Open-Meteo](https://open-meteo.com/) | Weather history 1991-today, forecasts, drought indicators, disease rules | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) (Open-Meteo); contains modified Copernicus Climate Change Service information. The free Open-Meteo API is for non-commercial use. |
| Sentinel-2 L2A via the NOSTRADAMUS Germany and Cyprus Data Cube STAC catalogues; COGs on Microsoft Planetary Computer | Field NDVI, scene discovery | Contains modified Copernicus Sentinel data (2020-2024); Copernicus free, full and open data policy |
| DWD Climate Data Center: phenology, soil moisture, regional precipitation, station data | Phenology calibration; validation references | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) (DWD open-data terms) |
| Statistisches Landesamt Sachsen-Anhalt: winter-wheat yields | Validation reference only | Website terms: private reuse allowed, public use needs prior consent (not yet obtained; see [DATA_DICTIONARY DD-10](docs/DATA_DICTIONARY.md)) |
| NOSTRADAMUS M1 and M4 outputs, IoT Observatory streams | Planned inputs | As agreed at onboarding |
| OpenStreetMap tiles (optional map background) | PWA map | (c) OpenStreetMap contributors; off by default, loaded only after the user switches them on |

Every dataset has an entry in [docs/DATA_DICTIONARY.md](docs/DATA_DICTIONARY.md). Third-party code and data
notices: [NOTICE](NOTICE).

## Validation summary

Measured on one Windows 11 laptop on 2026-11-30, re-run after the fixes of an independent review (Section 8.1 of
the report) and again after the fixes of the defects that this validation found (Section 8), all on the same day;
the test suite and the drought-effect replay search were run once more after a second review (Section 8.2). The
table shows the last run. Full details, methods and limits:
[validation/VALIDATION_REPORT.md](validation/VALIDATION_REPORT.md).

| Check | Result | Evidence |
|---|---|---|
| Test suite (online) | 442 passed, 1 skipped, 0 failed; statement coverage 91.92 % | T1 |
| Test suite (offline) | 432 passed, 11 network tests skipped, 0 failed | T1 |
| SPI vs same-method reference (SPI-3, 12,695 days) | max. absolute difference 1.45e-13 | S1 |
| Drought class vs documented drought years at DLG, 1991-2025 | 6 of 6 detected; 6 false alarms in 29 other seasons (POFD 0.21) | S2 |
| Growth-stage dates vs DWD stations, 1992-2004 (out of sample): stem elongation / heading / yellow ripeness | MAE 10.4 / 5.3 / 7.3 days (n = 195 / 196 / 188); skill vs long-term average 0.14 / 0.28 / 0.05 | S3 |
| Disease rules vs documented Saxon statements | 5 of 9 consistent (plausibility only, not field validation; five of the nine statements come from one LfULG sentence) | S4 |
| Drought effect on fungicide decisions, replay 1992-2025 (2 rain-fed fields) | 41 of 7,038 decisions changed (0.6 %), all by one step | Section 7.1 |
| Edge: 15 outage-and-crash runs of 3,456 readings | 0 lost, 0 duplicates stored | T2 |
| API: 200 sequential new risk cards | p95 0.578 s; 0 errors in 440 requests | T3 |
| API responses vs the OpenAPI document (14 calls, errors included) | 0 mismatches (2 before the fix of D2) | T5 |
| PWA accessibility (axe-core, 10 scans) | 0 critical, 0 serious, 0 moderate (4 moderate before the fix of D8) | T4 |
| PWA offline reload when served by the API | **failed** in the T4 run before the defect fixes (defect D1); since the fix the saved risk card renders 0.11 s after an offline reload and the start URL loads offline in 0.18 s (T4 re-run; also the browser test `pwa/tests/test_pwa_real_api.py`) | T4, pwa/tests |
| PWA first visit, bytes (served by the API) | 285,968 B with gzip and `Cache-Control` (687,064 B before the fix of D7) | T4 |
| Live STAC discovery, 2024 (Germany / Cyprus Data Cube) | 146 / 144 items, identical ids via AgroDuet's client | T5 |
| IoT Observatory adapter vs official SDK (mocked server) | `send_data` requests byte-identical to a direct SDK call; query and collection-creation requests on the SDK paths with the correct key (read / master), collection body valid against the SDK model | T5 |

**Verified, not validated:** the disease and economic decision layer (unit tests and a plausibility check only).
**Not yet used:** edge data are stored and re-evaluated for alerts in the cloud, but the risk card does not use
them and the PWA does not show them.

**Not yet validated:** field conditions, real M1/M4 outputs, `dc.load` inside Cube-in-a-Box, the live IoT
Observatory, Raspberry-Pi-class hardware and energy use, real users, logged irrigation, real expected yields.

## Roadmap (NOSTRADAMUS programme Sprints 1-4)

| Sprint | Months | Plan |
|---|---|---|
| 1 Training | M1-M2 | Re-calibrate the phenology temperatures (open defect D4); run the Data Cube backend with `dc.load` in the NOSTRADAMUS JupyterHub; IoT Observatory keys and live test; obtain M1/M4 sample outputs; real field geometries from DLG/ECoE |
| 2 Design | M3-M4 | Co-creation with the DLG Multi-Actor Platform (v0.1 tested with users); edge hardware and winter power budget; validation protocol committed to version control before data collection |
| 3 Development and validation | M5-M10 | Edge node at DLG syncing through the IoT Observatory; engine on M1, M4, Data Cube and IoTO data; calibration of the heuristics with DLG records; measured edge vs cloud vs mixed comparison; Cyprus replication note. Targets: TRL 5 (M6), TRL 6 (M10) |
| 4 Demonstration and assessment | M11-M12 | Live decisions at stem elongation on DLG fields, demonstration and training, final assessment. Target: TRL 7 |

## Documentation

* [validation/VALIDATION_REPORT.md](validation/VALIDATION_REPORT.md) - lab validation report (TRL 4)
* [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) - components, data flows, edge-cloud sync, trade-offs
* [docs/NOSTRADAMUS_INTEGRATION.md](docs/NOSTRADAMUS_INTEGRATION.md) - dependencies and compliance matrix (Annex 1.1 requirements)
* [docs/DATA_DICTIONARY.md](docs/DATA_DICTIONARY.md) - datasets ("Name Data Entry") and attribute tables
* [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) - execution options A-C, container, Cube-in-a-Box notes
* [docs/CONTRACT.md](docs/CONTRACT.md) - module contract and REST API table
* [pwa/README.md](pwa/README.md) - the PWA in detail
* [CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md), [CHANGELOG.md](CHANGELOG.md), [CITATION.cff](CITATION.cff)

## Licence

Apache License 2.0, see [LICENSE](LICENSE) and [NOTICE](NOTICE). Third-party components keep their own
licences (Leaflet: BSD-2-Clause; axe-core, validation tooling only: MPL-2.0).

Developed by MB Synergius Lab (Lithuania).
