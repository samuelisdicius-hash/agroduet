<!-- SPDX-License-Identifier: Apache-2.0 -->
# AgroDuet architecture (v0.1.0)

This document describes how the lab prototype is built: components, data flows, the edge-cloud
synchronisation, the offline behaviour of the PWA, and the trade-offs between edge, cloud and mixed
processing. Function signatures and the REST table are in [CONTRACT.md](CONTRACT.md); measured numbers come
from [../validation/VALIDATION_REPORT.md](../validation/VALIDATION_REPORT.md) and name their evidence file.

## 1. Design principles

1. **Consume, do not re-implement.** NOSTRADAMUS M1 (drought) and M4 (disease risk) outputs override
   AgroDuet's own indicators and rules when they are available. AgroDuet's rules are a transparent fallback
   and explanation layer; the M4 models are ECoE's and are not re-implemented.
2. **Offline-first at every tier.** The edge node keeps working and stores readings during outages; the API
   works from an on-disk cache; the PWA keeps cards and the app shell in the browser and queues observations.
3. **Explainable by construction.** Every score carries drivers (value, unit, signed weight, source), every
   card lists its data sources with provenance and age, and every recommendation lists its limitations.
   Heuristic parameters are named as such in the code and in the card.
4. **One contract.** All tiers share the pydantic models in `agroduet/models.py` (RiskCard, EdgeEvent,
   EdgeAlert, Observation, ...). The API serialises exactly these models; the PWA renders them.
5. **Portable.** Endpoints, keys and defaults come from environment variables; Earth-observation access sits
   behind an `EOBackend` interface with a STAC/COG implementation (tested) and a `datacube` implementation for
   Cube-in-a-Box (written, untested); a container image is described in the `Dockerfile`.

## 2. Mapping to the NOSTRADAMUS tiers

| NOSTRADAMUS tier (Annex 1.1, Section 3.1) | AgroDuet component | Runs on | v0.1 status |
|---|---|---|---|
| Tier A - App-Edge: field devices, local threshold alerts | Edge node (`agroduet/edge/`): normalisation and QC, local rules, ring buffer, transports | Raspberry-Pi-class gateway next to the sensors (target); tested as a process on a laptop | Lab-tested with simulated and replayed streams (T2) |
| Tier B - App-Logic: cloud analytics fusing IoT, EO and other data | Data access (`agroduet/data/`), drought (`agroduet/drought/`), phenology and disease (`agroduet/disease/`), fusion engine (`agroduet/engine/`), REST API (`agroduet/api/`) | Server or container; Cube-in-a-Box for `dc.load` | Lab-tested on ERA5, live STAC and Sentinel-2 (T1, T3, T5, S1-S6) |
| Tier C - App-GUI: user interface | Offline-first PWA (`pwa/`) | Browser on phone or desktop | Lab-tested with headless Chrome (T4); no user tests |

## 3. Components

```mermaid
flowchart TB
  subgraph TA["Tier A - edge node"]
    SEN["Sensors: air T/RH, rain, leaf wetness, soil moisture 10/30/50 cm, ..."]
    NODE["EdgeNode.ingest: units, QC flag, event_id + seq"]
    RULES["Local RuleEngine: infection conditions, soil moisture critical, frost, heat"]
    RB[("RingBuffer: SQLite WAL, events + counters + alerts + rule state")]
    TR["Transports: HTTP gzip / MQTT QoS 1 / IoTO SDK"]
    SEN --> NODE --> RULES
    NODE --> RB
    RULES --> RB
    RB --> TR
  end

  subgraph TB2["Tier B - cloud logic"]
    API["FastAPI app /api/v1 + OpenAPI"]
    STORE[("SQLite store: edge_events, edge_alerts, observations, edge_rule_state")]
    CRULES["Cloud RuleEngine: re-evaluates uploaded events"]
    FUS["engine.fusion.build_risk_card"]
    EXP["engine.explain: EN / DE / LT / EL texts"]
    WX["data.weather: Open-Meteo client + disk cache"]
    DRO["drought: SPI, soil-moisture percentile, NDVI anomaly, water balance, CDI class"]
    PHE["disease.phenology: growth stage"]
    DIS["disease.rules: infection conditions, daily scores"]
    M4A["disease.m4_adapter: M4 raster to field score"]
    EOB["data.eo_backends: StacEOBackend / DatacubeEOBackend"]
    STC["data.stac_eo: NostradamusStac client"]
    IOA["data.ioto: IoTOAdapter on the official SDK"]
    API --> STORE
    API --> CRULES
    API --> FUS
    FUS --> EXP
    FUS --> WX
    FUS --> DRO
    FUS --> PHE
    FUS --> DIS
    FUS --> M4A
    FUS --> EOB
    EOB --> STC
  end

  subgraph TC["Tier C - PWA"]
    UI["Views: field list, risk card, Why? drawer, scouting, settings"]
    SW["Service worker: shell cache, stale-while-revalidate data cache"]
    OB[("IndexedDB outbox")]
    UI --> SW
    UI --> OB
  end

  subgraph EXT["NOSTRADAMUS platform and external services"]
    OM[("Open-Meteo: ERA5 / ERA5-Land archive, forecast")]
    DC[("Data Cube STAC: germany-dc, cyprus-dc")]
    PC[("Microsoft Planetary Computer: signed COGs")]
    CIAB[("Cube-in-a-Box: datacube dc.load")]
    IOTO[("IoT Observatory")]
    M1[("M1 drought outputs")]
    M4[("M4 disease-risk outputs")]
  end

  TR -->|"POST /edge/events"| API
  TR -.->|"planned"| IOTO
  WX --> OM
  STC --> DC
  EOB --> PC
  EOB -.->|"inside CiaB"| CIAB
  IOA -.-> IOTO
  FUS -.->|"AGRODUET_M1_TEMPLATE"| M1
  M4A -.->|"AGRODUET_M4_TEMPLATE"| M4
  SW -->|"GET /fields, /riskcard, /i18n"| API
  OB -->|"POST /observations"| API
```

Dashed lines are interfaces that exist in code but were exercised only with mocks or not at all in v0.1
(see [NOSTRADAMUS_INTEGRATION.md](NOSTRADAMUS_INTEGRATION.md)).

### Module map

| Module | Responsibility | Key entry points |
|---|---|---|
| `agroduet/models.py` | Shared data contract (pydantic v2) | `RiskCard`, `DroughtStatus`, `DiseaseRisk`, `Recommendation`, `EdgeEvent`, `EdgeAlert`, `Observation`, `DataSourceRef` |
| `agroduet/config.py` | Sites, demo fields (placeholder geometries), endpoints, economic defaults | `SITES`, `FIELDS`, `CACHE_DIR`, `OFFLINE` |
| `agroduet/data/weather.py` | ERA5 / ERA5-Land history (`era5_seamless`) and forecasts from Open-Meteo; one request per site and year; gzip CSV cache; offline fallback to fixtures | `get_daily`, `get_hourly`, `get_forecast_daily`, `get_forecast_hourly` |
| `agroduet/drought/spi.py`, `indicators.py` | SPI (gamma, 1991-2020), soil-moisture percentile, NDVI anomaly, FAO-56 bucket, EDO CDI classification with 10-day persistence | `spi`, `assess_drought`, `drought_status`, `classify_cdi` |
| `agroduet/disease/phenology.py` | Photo-vernal-thermal time phenology calibrated on DWD stations | `growth_stage`, `growth_stage_series` |
| `agroduet/disease/rules.py` | Hourly infection conditions, daily disease scores 0-1 with drivers, 3-day forecast | `disease_risks`, `daily_risk_series` |
| `agroduet/disease/thresholds.py` | Infection thresholds shared by the cloud rules and the edge node; standard library only (no pandas or numpy) | `RULES`, `DISEASES_BY_CROP`, `interp_hours` |
| `agroduet/disease/m4_adapter.py` | Reads an M4 raster and returns the field mean score | `field_risk_from_m4` |
| `agroduet/data/stac_eo.py` | STAC 1.1.0 client for the NOSTRADAMUS Data Cube Explorer (paging, retries, disk cache, offline mode) | `NostradamusStac.search` |
| `agroduet/data/eo_backends.py` | Field NDVI from Sentinel-2 L2A: footprint filter, newest processing baseline, cloud filter, Planetary Computer signing, windowed COG reads, SCL mask, BOA offset; `datacube` variant; COG export | `StacEOBackend`, `DatacubeEOBackend`, `export_cog` |
| `agroduet/engine/fusion.py` | Risk card: data loading, drought x yield x economics, irrigation, nitrogen and scouting rules, M1/M4 overrides, confidence, overall level | `build_risk_card`, `yield_potential`, `economic_assessment` |
| `agroduet/engine/explain.py`, `agroduet/i18n/` | Text templates and number/date formats in EN, DE, LT, EL | `render` |
| `agroduet/engine/timeseries.py` | Daily series for charts (SPI-3, soil-moisture percentile, Zadoks, disease scores) | used by `/timeseries` |
| `agroduet/api/` | REST API, SQLite store, in-process caches, gzip request bodies, optional edge token | `app` |
| `agroduet/edge/` | Edge node, ring buffer, local rules, transports, simulator CLI | `EdgeNode`, `RingBuffer`, `python -m agroduet.edge.node` |
| `agroduet/data/ioto.py` | IoT Observatory adapter: events to records, batched push, windowed queries with de-duplication | `IoTOAdapter` |
| `pwa/` | Offline-first PWA | `index.html`, `sw.js`, `src/` |

## 4. Risk-card data flow

```mermaid
flowchart LR
  REQ["GET /fields/{id}/riskcard?date&lang"] --> CACHE{"API cache hit?"}
  CACHE -->|yes| OUT
  CACHE -->|no| LOAD["Load weather: daily since 1991, hourly 30 days, forecast 7 d / 3 d (replay: observed days)"]
  LOAD --> GS["Growth stage (Zadoks)"]
  LOAD --> DR["Drought indicators and CDI class"]
  NDVI["NDVI series (cache or fixture)"] --> DR
  M1["M1 class (if configured)"] -->|overrides| DR
  LOAD --> DS["Disease scores + 3-day forecast"]
  GS --> DS
  M4["M4 scores (if configured)"] -->|overrides| DS
  DR --> YP["Attainable yield = expected yield x (1 - class penalty x stage weight)"]
  GS --> YP
  YP --> ECO["Economics per disease: expected loss x efficacy x price vs cost"]
  DS --> ECO
  ECO --> RECS["Recommendations: fungicide, irrigation, nitrogen timing, scouting"]
  DR --> RECS
  RECS --> CONF["Confidence, overall level, limitations"]
  CONF --> TXT["Texts in the requested language"]
  TXT --> OUT["RiskCard JSON"]
```

Steps inside `fusion.build_risk_card(field, on, lang=...)`:

1. **Weather.** Daily history from 1 January 1991, hourly history for the last 30 days, and the next 7 daily /
   3 hourly days. For a live card the next days come from the Open-Meteo forecast; for a replay they are the
   observed days (perfect-forecast assumption, `limit.replay_perfect_forecast`). For replays before 2021 the
   drought module receives data up to 2020-12-31 so that its 1991-2020 reference period is complete
   (`limit.replay_reference_period`); phenology and disease rules see data up to the card date only.
2. **Growth stage** from the season's sowing date (same month and day before the card date).
3. **Drought status** from SPI-1, SPI-3, the root-zone soil-moisture percentile, the NDVI anomaly (only if a
   valid scene lies within the 376-day look-back) and the bucket water balance; a configured M1 class replaces
   the indicator class.
4. **Disease scores** per crop (wheat: septoria, yellow rust, brown rust, powdery mildew, Fusarium head blight;
   barley: net blotch, yellow rust, brown rust, powdery mildew); configured M4 scores replace rule scores per
   disease.
5. **Attainable yield.** `yield_potential = expected_yield x (1 - CDI penalty x stage weight)`. The class
   penalties (normal 0, watch 0.05, warning 0.15, alert 0.30, partial recovery 0.10, recovery 0.05) are
   heuristic; the stage weights follow the FAO-33 Ky values for winter wheat (0.20 / 0.60 / 0.50 by period,
   as reproduced in FAO Irrigation and Drainage Paper 66). Irrigated plots keep their full yield under the
   stated assumption that the irrigation advice is followed.
6. **Economics** per disease: expected loss = attainable yield x maximum loss fraction x score squared x stage
   sensitivity; avoidable loss = expected loss x efficacy x price; net benefit = avoidable loss - treatment
   cost; decision treat / do not treat / borderline with a +-10 EUR/ha band. The maximum loss fraction is
   0.6 x the upper loss reported in the literature cited in `engine/fusion.py`; the 0.6 scaling, the squared
   score and the stage curves are heuristics.
7. **Other actions:** irrigation when depletion exceeds readily available water (FAO-56, p = 0.55) and less than
   10 mm of rain is expected in 3 days (refill to 80 % of total available water, rounded to 5 mm); delay of
   nitrogen top-dressing at Zadoks 30-39 when the 0-7 cm soil-moisture percentile is below 20 and less than
   5 mm of rain is expected in 5 days; scouting prompts.
8. **Confidence and overall level.** The drought class raises the overall level fully only between Zadoks 21
   and 86 with a 7-day mean temperature of at least 5 C (heuristic); otherwise by one level less.
9. **Texts** are rendered from the i18n catalogues (143 keys per language) with language-specific number and
   date formats.

## 5. Edge-cloud synchronisation

```mermaid
sequenceDiagram
  autonumber
  participant S as Sensor
  participant N as EdgeNode (Tier A)
  participant B as RingBuffer (SQLite)
  participant T as Transport (HTTP gzip)
  participant A as AgroDuet API (Tier B)
  participant DB as API store (SQLite)
  participant R as Cloud RuleEngine

  S->>N: reading (variable, value, unit, time)
  N->>N: normalise units, QC flag, event_id (UUID), seq + 1
  N->>N: local rules (infection conditions, frost, soil moisture)
  N->>B: append event + rule state + alerts in one transaction
  Note over N,B: alerts are raised locally, without the cloud
  loop every sync attempt
    N->>B: peek_batch(500)
    N->>T: send(batch)
    alt uplink down
      T--xN: TransportUnavailable
      N->>N: back-off 2 s, 4 s, ... max 300 s (+-10 % jitter)
    else uplink up
      T->>A: POST /api/v1/edge/events (gzip)
      A->>DB: insert, ignore known event_id
      A->>R: new events of each device
      R->>DB: alerts with deterministic ids, persisted rule state
      A-->>T: accepted n, duplicates m (n + m = batch size)
      alt acknowledgement received
        T-->>N: acknowledged event_ids
        N->>B: ack(event_ids) deletes them
      else acknowledgement lost
        Note over N,A: the batch stays in the buffer and is sent again, the API counts it as duplicates
      end
    end
  end
```

Guarantees and limits (evidence in T2 and Section 7.3 of the validation report):

* **At-least-once delivery, exactly-once storage.** `event_id` is the idempotency key end to end; the API
  answers `accepted + duplicates = batch size`. In 15 kill-and-outage runs: 0 lost, 0 stored duplicates.
* **Durability.** Events, counters, rule state and alerts are written in one SQLite transaction. WAL with
  `synchronous=NORMAL` survives a process crash (tested by hard kills); SQLite documents that the last
  transactions may roll back after a power cut, so `synchronous=FULL` is available for Pi deployments
  (not benchmarked).
* **Capacity.** Default 100,000 readings; when full, the oldest readings are dropped and counted
  (`appended = acknowledged + pending + dropped`).
* **Same alerts in edge and cloud.** Alert ids are deterministic; the cloud keeps each device's rule state in
  the `edge_rule_state` table, so episodes continue across upload batches. Edge and cloud produced the same 7
  alert ids in both integration runs.
* **Crop for cloud rules.** From `AGRODUET_EDGE_DEVICE_CROPS`, else the crop of the nearest demo field within
  2 km of the device coordinates (heuristic).
* **MQTT and IoT Observatory.** The MQTT transport confirms events only after the broker's PUBACK (QoS 1). The
  IoT Observatory stores a new row for each re-delivered record; the adapter removes duplicates by `event_id`
  when reading.
* **Back-off after partial progress (fix of D5):** a sync call that made progress (earlier batches acknowledged)
  before it failed restarts the back-off at its base delay; before the fix it counted as a plain failure, so the
  back-off could stay at its 300 s cap after a long outage (`tests/test_edge.py`,
  `test_backoff_restarts_at_base_when_a_failed_call_made_progress`). T2 after the fix: with 15 % lost
  confirmations the buffer is empty a median of 47 s (15-355 s) after the uplink returns, 328-663 s before; a
  first attempt without any acknowledged batch still waits the capped back-off once.

## 6. PWA offline behaviour

* **App shell:** precached at install in `agroduet-shell-<VERSION>`; old caches are deleted on activation.
* **Navigation:** network first with a 4 s timeout, cached `index.html` when offline.
* **Data:** `GET /api/v1/*` responses are served stale-while-revalidate from `agroduet-data-v1` (at most 300
  entries); each stored response carries its fetch time, so the UI shows the age of the data, and the card's
  `offline_valid_until` drives the "expired" banner (24 h for live cards, 30 days for replay cards).
* **Outbox:** scouting observations are written to IndexedDB first and sent when online, on the `online`
  event, by Background Sync (Chromium) and by a back-off timer; the API de-duplicates on `client_id`.
* **`Vary` and the shell cache (fix of D1):** the service worker looks up the app shell with
  `ignoreVary: true`, and the API applies CORS to `/api/*` only, so its static files carry no `Vary: Origin`.
  Before the fix, the CORS middleware added `Vary: Origin` to static files, Chrome sends `Origin` with
  module-script requests but not with the precache requests, so the shell lookup missed the precached modules:
  the offline start failed when the API served the PWA (T4). Regression tests: the PWA's offline test runs
  against a development server that sends `Vary: Origin`, and `pwa/tests/test_pwa_real_api.py` reloads the
  risk card and the start URL offline with the real API. The T4 re-run confirms the fix (saved card rendered
  0.11 s after the offline reload, start URL 0.18 s).
* **Delivery by the API (fix of D7):** text files of the app shell are sent gzip-compressed to clients that
  accept it, with `Cache-Control: no-cache` (revalidation by `ETag`) for `index.html`, `sw.js`, the manifest and
  the other unversioned files, and `public, max-age=86400` for `vendor/` and `icons/`.

## 7. REST API

FastAPI, OpenAPI 3.1 at `/docs` and `/openapi.json`; 11 paths and 13 operations (T5).

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/health` | Liveness and version |
| GET | `/api/v1/sites` | Demonstration sites |
| GET | `/api/v1/fields` | Demo fields as GeoJSON |
| GET | `/api/v1/fields/{field_id}/riskcard` | Risk card for `date` (default today) and `lang`; optional `price_eur_t`, `treatment_cost_eur_ha`, `efficacy` |
| GET | `/api/v1/fields/{field_id}/timeseries` | Daily SPI-3, soil-moisture percentile, Zadoks and disease scores |
| POST | `/api/v1/edge/events` | Edge readings, idempotent on `event_id`, gzip accepted |
| POST | `/api/v1/edge/alerts` | Alerts raised on an edge node, idempotent on `alert_id` |
| GET | `/api/v1/edge/alerts` | Edge and cloud-recomputed alerts |
| POST | `/api/v1/observations` | Scouting observation, idempotent on `client_id` |
| GET | `/api/v1/observations` | Stored observations |
| GET | `/api/v1/datasources` | Provenance records of all data sources |
| GET | `/api/v1/eo/scenes` | Sentinel-2 scene summaries from the NOSTRADAMUS Data Cube STAC |
| GET | `/api/v1/i18n/{lang}` | Text catalogue for the PWA |

Request limits: 16 MiB body, 32 MiB after gunzip, 10,000 events per request. Errors: 404 unknown field,
422 invalid input or future date, 503 when data are unavailable (for example offline without a cache).
Since the fix of D2 every error status is declared in the OpenAPI document with its real body, and every 422
has FastAPI's validation-error shape (`{"detail": [{"loc", "msg", "type"}]}`); a test validates the error
bodies against `/openapi.json`.

## 8. State and caches

| Where | What | Lifetime |
|---|---|---|
| Edge: SQLite file (`--db`) | Pending events, counters (appended, acknowledged, dropped), last sequence number per device, rule state, alerts | Until acknowledged (events); permanent (counters) |
| API: SQLite (`AGRODUET_DB_PATH`) | `edge_events`, `edge_alerts`, `observations`, `edge_rule_state` | Permanent (no retention policy in v0.1) |
| API: process memory | Risk-card cache (live 15 min, replay 6 h), time series (1 h), EO scenes (1 h); LRU with 256 entries | Process lifetime; not shared between workers |
| Disk cache (`AGRODUET_CACHE_DIR`) | Open-Meteo responses per site and year (gzip CSV), STAC searches, processed EO scenes (JSON) | Old years and old STAC ranges kept; recent data refreshed |
| Browser | Shell, runtime and data caches; IndexedDB outbox; settings in `localStorage` | Until replaced or cleared by the user |

## 9. Edge, cloud and mixed processing: trade-offs

Annex 1.1 (Sections 3.1 and 3.7) asks applications to compare edge-only, cloud-only and mixed solutions,
including energy, bandwidth, latency and behaviour under weak connectivity. AgroDuet v0.1 implements the
**mixed** design. The table compares the three options for AgroDuet's functions. Numbers are measurements
from the validation report (laptop, not field hardware) unless marked otherwise.

| Criterion | Edge only (Tier A) | Cloud only (Tier B) | Mixed (AgroDuet v0.1) |
|---|---|---|---|
| What can be computed | Local threshold alerts from on-site sensors only. The risk card needs 35 years of weather history, Sentinel-2 archives, M1/M4 rasters and the economics; the engine's runtime dependencies take 426 MB installed and a card process peaks at 239 MiB (T6) | Everything, but only while connected | Edge: sensing, QC, buffering, time-critical alerts. Cloud: fusion, risk card, economics. PWA: offline reading and data entry |
| Alert latency | Within the ingest call: p95 0.34-0.35 ms per reading including the SQLite commit (T2, laptop) | Depends on the uplink; no alert during an outage | Local alert at once; the cloud recomputes the same alert ids after upload (7 = 7, Section 7.3) |
| Behaviour during an outage | Continues; nothing leaves the field | Readings lost unless the device buffers them; no alerts | Continues; buffered readings delivered afterwards: 0 lost in 15 runs; a 7-day outage used 8.06 % of the buffer (T2) |
| Data sent per device-day (11-variable station) | Only alerts (not measured) | One gzip request per 15-minute record: 60,509 B; raw JSON would be 217,016 B (T2) | gzip batches of 500 readings: 35,013 B, about 6 times less than raw JSON and 1.7 times less than one request per record (T2). With 15 % lost confirmations, re-deliveries add about 28 % on the wire (24,240 vs 18,885 B per device-day, averaged over both devices) |
| Field compute | Local rules: 0.117 ms CPU per reading on the laptop (T6; a coarse CPU clock, see the report), about 0.13 s CPU per day for 1,152 readings | Negligible on the device | Same as edge only |
| Cloud compute | None | Every card and every alert in the cloud | Cards in the cloud: 1.58 s CPU for the first card of a process, 0.53 s for further cards; repeat requests from cache in 1.1 ms (T3, T6) |
| Field energy | Lowest radio use | Highest radio use (continuous streaming) | Radio on only for batched uploads; **not measured in v0.1** |
| Software on the device | Rules only | Minimal | Rules shared with the cloud through a dependency-free threshold module; since the fix of D6 the edge process loads neither pandas nor numpy (T6: 50 MiB RSS after 3,456 readings; 97 MiB before the fix) |

**Energy reasoning (not measured in v0.1).** The CPU work per reading is small (about 0.13 s of laptop CPU
per day for 12 channels at 15-minute intervals), so the energy of a field node depends mainly on the idle draw
of the board and on how long the radio is on. Batching with gzip reduces both the bytes and the number of
connections per day. To size the planned solar-powered field node, the PVGIS off-grid calculator of the EU
Joint Research Centre was queried (Bernburg 51.82 N 11.70 E, 100 Wp panel at 60 degrees facing south, 384 Wh
battery, 20 % discharge cut-off, years 2005-2023): with an assumed constant load of 4.5 W (108 Wh/day) the
battery is empty on 40.41 % of December days; with 1.5 W (36 Wh/day) on 0 % of days in every month. These loads
are assumptions, not measurements of AgroDuet hardware (queries run on 2026-11-30:
[108 Wh/day](https://re.jrc.ec.europa.eu/api/v5_3/SHScalc?lat=51.82&lon=11.70&peakpower=100&batterysize=384&consumptionday=108&cutoff=20&angle=60&aspect=0&outputformat=json),
[36 Wh/day](https://re.jrc.ec.europa.eu/api/v5_3/SHScalc?lat=51.82&lon=11.70&peakpower=100&batterysize=384&consumptionday=36&cutoff=20&angle=60&aspect=0&outputformat=json)).
Sprint 3 measures the three options on the same recorded sensor log: field Wh/day (power meter on the node),
bytes per day, cloud CPU time, alert latency and availability during outages.

## 10. Security and privacy (lab prototype)

* No secrets in the code; IoT Observatory keys, MQTT credentials and the edge token come from environment
  variables; `.env` files and databases are excluded by `.gitignore`.
* `POST /api/v1/edge/*` and `GET /api/v1/observations` require a bearer token (`AGRODUET_EDGE_TOKEN`); without
  a configured token they are closed (HTTP 403) unless `AGRODUET_EDGE_AUTH=off` opens them for local lab use.
  `POST /api/v1/observations` (the PWA outbox) and the other GET endpoints have no authentication in v0.1 but
  are bounded (input limits, 16 MB body limit, per-client rate limit on observations and scene searches);
  CORS allows localhost only unless extended. This is acceptable for a lab prototype on localhost only.
* Edge credentials (API token, MQTT user/password) are sent only over TLS or to a loopback host.
* Scouting observations can contain a GPS position (opt-in per observation) and free text, which may be
  personal data; v0.1 has no retention or deletion policy on the server.
* The PWA uses a strict Content-Security-Policy, renders data with `textContent` only, keeps settings on the
  device, and loads OpenStreetMap tiles only when the user switches the map background on (off by default since
  the review fixes of 2026-11-30; a browser test checks that a fresh profile requests no tile).
* The API serves only the PWA's app shell (allow-list), never `pwa/tests`, `pwa/tools` or `pwa/dev_server.py`,
  and adds basic security headers (`X-Content-Type-Options`, `Referrer-Policy`, `X-Frame-Options`, CSP
  `frame-ancestors`); `/docs` uses a pinned Swagger UI with Subresource Integrity.

## 11. Known architectural limitations

* One API worker; caches and the edge rule-state lock are per process. Several workers need database-level
  locking first.
* Attainable yield is a snapshot (current class x current stage), not accumulated drought damage; economics
  are per disease (one spray pass per "treat" item).
* Irrigation already applied cannot be recorded yet: for irrigated plots the water balance assumes that every
  earlier AgroDuet advice was applied in full on the following day (`limit.irrigation_assumed_applied`); a log
  can be passed to the engine (`irrigation_log`) but not yet through the API or the PWA.
* **Edge data do not reach the user yet:** risk cards do not use in-situ edge or IoT Observatory data, and the
  PWA has no view of edge alerts; the cloud stores edge events and re-evaluates edge alerts (API only).
* The M1 and M4 file layouts are assumptions until onboarding; both adapters were tested on mock rasters only.
* `DatacubeEOBackend` has not run against a real Open Data Cube index.
