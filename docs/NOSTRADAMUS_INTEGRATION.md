<!-- SPDX-License-Identifier: Apache-2.0 -->
# NOSTRADAMUS integration and compliance matrix (AgroDuet v0.1.0)

This document lists the NOSTRADAMUS interfaces, developer tools, EO datasets and external services AgroDuet
depends on (requirement REQ-SA-01) and maps AgroDuet v0.1.0 against the requirements of NOSTRADAMUS Open Call
#1, Annex 1.1 (Technical Specification). Status as of 2026-11-30; the rows on publication and version control
(REQ-POS-01, REQ-POS-03, REQ-POS-05, REQ-PROG-08) were updated on 2026-12-01, after the repository was published.

AgroDuet is developed independently by MB Synergius Lab and is not part of the NOSTRADAMUS project. Access to
the IoT Observatory, the DataHub / JupyterHub workspaces and the M1/M4 outputs is granted only at onboarding;
v0.1 therefore tests those interfaces with mocks, and this is stated in every affected row.

**Status legend**

* **done** - implemented in v0.1 and tested against the real interface (or, for documentation requirements,
  the document exists);
* **partial** - implemented, but tested only with mocks or fakes, or only part of the requirement is met;
* **planned** - not implemented in v0.1; the Sprint that addresses it is named;
* **n/a (platform)** - the requirement is addressed to the NOSTRADAMUS platform; AgroDuet's part is stated.

Sprints follow Annex 1.1 Section 5: S1 Training (M1-M2), S2 Design (M3-M4), S3 Development and Validation
(M5-M10), S4 Demonstration and Assessment (M11-M12).

## 1. Dependencies and their role (REQ-SA-01)

| Dependency | Kind | Purpose and role in AgroDuet | AgroDuet code | v0.1 status |
|---|---|---|---|---|
| NOSTRADAMUS Germany Data Cube Explorer STAC (`https://germany-dc.nostradamus-platform.eu/explorer/stac`), collection `s2_l2a` | NOSTRADAMUS EO dataset and catalogue | Discover Sentinel-2 L2A scenes over the DLG fields; field NDVI and NDVI anomaly feed the drought class; scene list in `GET /api/v1/eo/scenes` | `agroduet/data/stac_eo.py`, `agroduet/data/eo_backends.py` | Used live (T5, S6) |
| NOSTRADAMUS Cyprus Data Cube Explorer STAC (`https://cyprus-dc.nostradamus-platform.eu/explorer/stac`), `s2_l2a` | NOSTRADAMUS EO dataset and catalogue | Same for the Acheleia replication site | same | Discovery used live (T5); no NDVI computed yet |
| Switzerland, Slovenia, Serbia Data Cube STAC endpoints | NOSTRADAMUS EO catalogues | Configurable for transfer to other sites | `stac_url_for` in `stac_eo.py` | Not used |
| Microsoft Planetary Computer (asset hosting and SAS signing of the Data Cube asset links) | External EO repository used by the Data Cube | Signed, windowed reads of the B04, B08 and SCL Cloud Optimized GeoTIFFs and of the product metadata (BOA offset) | `eo_backends.py` (`planetary_computer.sign`) | Used live (79 scenes read, 0 failures) |
| Cube-in-a-Box / Open Data Cube Python API (`datacube.Datacube().load`) in the NOSTRADAMUS JupyterHub | NOSTRADAMUS developer tool | Operational path for Data Cube data inside the platform runtime | `DatacubeEOBackend` in `eo_backends.py` | Written; tested only with a fake datacube |
| NOSTRADAMUS IoT Observatory, via the official SDK `nostradamus-ioto-sdk` 0.1.0 (MIT) | NOSTRADAMUS API and developer tool | Push edge readings (write key), query in-situ series (read key), create the AgroDuet collection (master key) | `agroduet/data/ioto.py`, `IoTOTransport` in `agroduet/edge/transport.py` | Tested against a mocked HTTP server; no live keys |
| IoT Observatory Edge Gateway (MQTT) | NOSTRADAMUS edge interface | Lightweight uplink from the edge node (QoS 1) | `MqttTransport` in `agroduet/edge/transport.py` | Tested with an in-process amqtt broker, not with the gateway |
| Module M1 Drought Monitoring / Early Warning (Combined Drought Indicator outputs) | NOSTRADAMUS module output | Primary drought class at DLG when available; overrides AgroDuet's indicator class | `discover_m1_class`, `apply_m1_class` in `agroduet/engine/fusion.py`; class mapping in `agroduet/drought/indicators.py` | Tested with mock rasters; product encoding to be confirmed |
| Module M4 Pest Management (daily 10 m disease-risk rasters) | NOSTRADAMUS module output | Primary disease scores when available; override rule scores per disease. AgroDuet consumes outputs only | `agroduet/disease/m4_adapter.py`, `discover_m4_scores` in `fusion.py` | Tested with mock rasters; file layout to be confirmed |
| Application Generation Engine (AGE) and low-code tools | NOSTRADAMUS developer tool | Express AgroDuet's edge alert rules and a dashboard widget in the AGE formats | - | Planned (S3) |
| Agricultural market and socio-economic data (Annex 1.1, Task 3.3) | NOSTRADAMUS data | Replace the default grain prices of the economic check | - | Planned (S1 access, S3 use) |
| Open-Meteo archive and forecast APIs (ERA5 / ERA5-Land reanalysis, forecasts) | External data service | Weather history 1991-today for SPI and percentiles, hourly data for disease rules, forecasts; CC BY 4.0; free tier for non-commercial use | `agroduet/data/weather.py` | Used live; replaceable by IoTO and Data Cube data through the same DataFrame contract |
| Deutscher Wetterdienst open data | External data service | Phenology calibration (B2); validation references (S2, S3) | `agroduet/disease/phenology_calibration.py`, `validation/science/` | Used (fixtures and validation) |
| Statistisches Landesamt Sachsen-Anhalt | External data | Validation reference only (yields) | `validation/science/drought_backtest.py` | Used in validation; reuse consent pending (DATA_DICTIONARY DD-10) |
| OpenStreetMap tiles | External service | Optional map background in the PWA | `pwa/src/map.js` | Off by default (opt-in in Settings; checked by a browser test with a fresh profile) |

## 2. How AgroDuet uses the three NOSTRADAMUS data interfaces (REQ-DATA-02, REQ-DATA-03)

| Interface | What AgroDuet takes | What it contributes to the risk card |
|---|---|---|
| EO Data Pipelines / STAC | Sentinel-2 L2A items over each field (bbox, time range), asset links, cloud cover, footprint, processing baseline | Field NDVI series, NDVI anomaly (drought class input, especially the EDO "alert" class), data provenance |
| Data Cube (`dc.load` inside Cube-in-a-Box) | The same Sentinel-2 measurements as arrays, without leaving the platform | Same as above, as the operational path inside the platform |
| IoT Observatory data streams | In-situ air temperature, humidity, rain, leaf wetness and soil moisture of the demonstration-site stations and the AgroDuet edge node | Planned: hourly weather and soil moisture for the disease rules and the water balance at field scale, instead of reanalysis grid cells |

## 3. Compliance matrix (Annex 1.1)

### Software architecture

| ID | Requirement (short) | Status v0.1 | Evidence (file / test) | Plan (Sprint) |
|---|---|---|---|---|
| REQ-SA-01 | Document the NOSTRADAMUS APIs, developer tools, EO datasets and external services used, with purpose and role | done | Section 1 of this file; `docs/DATA_DICTIONARY.md`; `README.md` (data sources) | Update at each sprint report (S1-S4) |

### EO services and third-party integration

| ID | Requirement (short) | Status v0.1 | Evidence (file / test) | Plan (Sprint) |
|---|---|---|---|---|
| REQ-EO-1 | Use the NOSTRADAMUS EO data pipelines to discover and access EO data; integrate external EO repositories where relevant | partial | Discovery through the Germany and Cyprus Data Cube Explorer STAC, access to the Sentinel-2 COGs on Planetary Computer: `tests/test_stac_eo.py` (3 live tests), T5 in `validation/results/tech_t5_interop.json`, S6 | S1: connect to the EO Data Pipelines catalogue of the DataHub, if it differs from the Data Cube Explorer |
| REQ-EO-02 | Be able to use the demonstration-site datasets already generated | partial | Germany Data Cube `s2_l2a` over the DLG demo fields 2020-2024 (`tests/fixtures/eo_ndvi_*.csv`); Cyprus Data Cube discovery (T5) | S1: inventory of the DLG and ECoE datasets (stations, UAV, M1/M4 outputs); S3: use them in the back-cast |
| REQ-EO-03 | Discover EO data through the NOSTRADAMUS STAC catalogue and use its metadata and asset references | done | `NostradamusStac` queries `/collections/s2_l2a/items` (STAC 1.1.0) with paging; the NDVI backend uses item assets, cloud cover, footprint and processing baseline; T5: same 146 (Germany) and 144 (Cyprus) item ids as raw requests | S1: confirm the catalogue to use in operation |
| REQ-EO-04 | Spatial, temporal and metadata-based selection; CQL where applicable | partial | bbox and datetime are applied by the server; cloud cover, footprint coverage, duplicate acquisitions and processing baseline are filtered by the client after the query; no CQL filter is sent | S1: test CQL2 / query support of the catalogue and move the cloud filter to the server |
| REQ-EO-05 | Package additional EO processing per OGC 20-089r1 (CWL and containers) | planned | The field-NDVI step is a Python function (`StacEOBackend.ndvi_timeseries`); a `Dockerfile` exists for the API (written, not yet built); no CWL description | S3: CWL description and container for the field-NDVI step, run on the DataHub (backlog priority to be agreed with the mentors in S2) |
| REQ-EO-06 | Added-value EO outputs with platform metadata, catalogued in STAC | partial | Field NDVI series with a metadata file (`tests/fixtures/eo_ndvi_*.meta.json`); `export_cog` writes Cloud Optimized GeoTIFFs (`tests/test_stac_eo.py::test_export_cog_roundtrip_2d`); no STAC items are produced | S3: publish derived products with STAC items and Data Dictionary entries |
| REQ-EO-07 | Reusable processing service through the NOSTRADAMUS processing API / OGC API - Processes | planned | AgroDuet exposes a REST API with OpenAPI 3.1 (T5), not an OGC API - Processes endpoint | S3: decide with the platform partners whether the risk-card computation is offered as an OGC API - Processes process |

### Data access: general

| ID | Requirement (short) | Status v0.1 | Evidence (file / test) | Plan (Sprint) |
|---|---|---|---|---|
| REQ-DATA-01 | Use the documented NOSTRADAMUS data APIs and interfaces where relevant | partial | STAC used live; IoT Observatory through the official SDK (mocked server); `dc.load` backend (fake datacube); M1/M4 adapters (mock rasters) | S1: proof of connection to every interface |
| REQ-DATA-02 | The three data interfaces: EO pipelines, Data Cube, IoTO streams | partial | One adapter per interface: `stac_eo.py` / `StacEOBackend`, `DatacubeEOBackend`, `ioto.py`; only STAC exercised live | S1-S3 |
| REQ-DATA-03 | Identify the interfaces used and how their data contribute | done | Section 2 of this file; `docs/ARCHITECTURE.md` | Refine in the S2 design report |

### EO data pipelines

| ID | Requirement (short) | Status v0.1 | Evidence (file / test) | Plan (Sprint) |
|---|---|---|---|---|
| REQ-DATA-EO-01 | Standards-based EO discovery through a STAC catalogue API | done (consumer side; the requirement addresses the platform) | AgroDuet's client works against the STAC 1.1.0 API of both country cubes (T5) | - |
| REQ-DATA-EO-02 | Query EO data by spatial, temporal and property criteria | partial | As REQ-EO-04 | S1 |
| REQ-DATA-EO-03 | Use CQL filtering where advanced filtering is needed | planned | Not used in v0.1 | S1: test CQL2 support |
| REQ-DATA-EO-04 | Identify EO data through STAC items, collections and asset references, not undocumented interfaces | done | Asset links are taken from STAC items only; per-collection items endpoint; no storage listing | - |
| REQ-DATA-EO-05 | Use the NOSTRADAMUS mechanisms for authenticated access (signed URLs, API access) | done | Every asset link is signed with `planetary_computer.sign` before reading; live run: 79 scenes read, 0 failures (`tests/fixtures/eo_ndvi_dlg-ww-01.meta.json`) | S1: use the DataHub credentials if the platform provides its own |
| REQ-DATA-EO-06 | Cloud-native partial access instead of full downloads | done | Only the field window is read: 78.8 MB in 474 HTTP range requests for 79 scenes (about 1.0 MB per scene), same metadata file | - |

### Data Cubes

| ID | Requirement (short) | Status v0.1 | Evidence (file / test) | Plan (Sprint) |
|---|---|---|---|---|
| REQ-DATA-CUBE-01 | Access Data Cube data through the documented Data Cube API (Open Data Cube Python API) | partial | `DatacubeEOBackend` calls `datacube.Datacube().load(...)`; tested only with a fake datacube (`tests/test_stac_eo.py::test_datacube_backend_with_fake_datacube`) | S1: run in the NOSTRADAMUS JupyterHub (image `ghcr.io/livingearthlab/cube-in-a-box`) on the Germany cube and compare with the STAC backend |
| REQ-DATA-CUBE-02 | Select the spatial, temporal and thematic dimensions | partial | Product `s2_l2a`, measurements B04, B08, SCL, field bounding box and time range in both backends | S1 |
| REQ-DATA-CUBE-03 | Retrieve or process the required subsets | partial | Field-window subsets through STAC/COG work live (S6); the `dc.load` path is untested | S1 |
| REQ-DATA-CUBE-04 | Use Data Cube data from the supported development and processing environments | planned | v0.1 ran outside the platform | S1 (JupyterHub), S3 (batch runs in the Cube-in-a-Box image) |
| REQ-DATA-CUBE-05 | Identify the demonstration-site Data Cube datasets used | done | Germany Data Cube `s2_l2a`, 2020-01-01 to 2024-12-31, tile 32UPC, over the DLG demo fields; Cyprus Data Cube `s2_l2a`, tile 36SVD (discovery only): `docs/DATA_DICTIONARY.md` DD-03 and DD-04 | Update when the real field geometries arrive (S1) |

### IoT Observatory data streams

| ID | Requirement (short) | Status v0.1 | Evidence (file / test) | Plan (Sprint) |
|---|---|---|---|---|
| REQ-DATA-IOTO-01 | Access in-situ data only through the documented IoTO interfaces | partial | `IoTOAdapter` and `IoTOTransport` use the official SDK 0.1.0; `send_data` requests byte-identical to a direct SDK call, query and collection-creation requests on the SDK paths with the correct key, collection body valid against the SDK model (T5, mocked server); the edge node sends through these transports only | S1: live keys |
| REQ-DATA-IOTO-02 | Consume the authorised in-situ measurements | planned | `query_series` (window splitting at the server's row cap, de-duplication by `event_id`) and `events_to_hourly_weather` tested against a fake IoTO server (`tests/test_ioto.py`); no live data | S1 (keys), S3 (station and edge-node data in the risk card) |
| REQ-DATA-IOTO-03 | Handle measurement metadata: time, sensor or source, variable, units | partial | `EdgeEvent` carries UTC time, `device_id`, `seq`, `variable`, `value`, `unit`, position and QC flag; records add CF standard names where checked (`agroduet/data/ioto.py`); the station schemas of the demonstration sites are not known yet | S1: map the DLG and ECoE station schemas |
| REQ-DATA-IOTO-04 | Use the NOSTRADAMUS authentication and authorisation | partial | API keys sent by the SDK; write, read and master keys from environment variables; the correct key per operation verified (T5, mocked) | S1: live keys |

### Reusable demonstration-site datasets

| ID | Requirement (short) | Status v0.1 | Evidence (file / test) | Plan (Sprint) |
|---|---|---|---|---|
| REQ-DATA-DEMO-01 | NOSTRADAMUS provides demonstration-site datasets for reuse | n/a (platform) | AgroDuet's part: request the datasets | S1: data inventory request |
| REQ-DATA-DEMO-02 | Use the demonstration-site datasets through the NOSTRADAMUS interfaces | partial | Data Cube `s2_l2a` over DLG and Acheleia via STAC; no in-situ, M1 or M4 demonstration data yet | S1-S3 |
| REQ-DATA-DEMO-03 | Identify the demonstration datasets used to develop, test or validate (site, data type) | done | `docs/DATA_DICTIONARY.md`; `validation/VALIDATION_REPORT.md` Sections 3 and 5 | Update at each sprint |

### Open science and source code

| ID | Requirement (short) | Status v0.1 | Evidence (file / test) | Plan (Sprint) |
|---|---|---|---|---|
| REQ-POS-01 | Open source in a public, version-controlled repository | done | Apache-2.0 (`LICENSE`, `NOTICE`), SPDX headers in source files; public Git repository on GitHub since 2026-11-30, with GitHub private vulnerability reporting enabled right after the first push (`SECURITY.md`; P4 resolved, validation report Section 8) | Commit future validation protocols before running the analysis |
| REQ-POS-02 | Documentation for understanding, reproduction and reuse: installation, deployment, dependencies, configuration, API, integration, licensing | done | `README.md`, `docs/DEPLOYMENT.md`, `docs/ARCHITECTURE.md`, `docs/CONTRACT.md`, OpenAPI at `/docs`, this file, `LICENSE`, `NOTICE`, `CITATION.cff` | Keep current; verify the container build (S1) |
| REQ-POS-03 | "As open as possible": no personal data, confidential data, credentials or keys | done | No credentials in the code (environment variables; `.gitignore` excludes `.env`, databases and caches); P1 resolved on 2026-11-30 (test logs with local paths deleted or anonymised); P2 resolved (the per-year third-party yields and their detrended anomalies are not published, only aggregate results and the list of shortfall years; DD-10); before the first public push (2026-11-30), searches of all tracked files for personal data and for keys or tokens found none apart from test dummies; a wider audit on 2026-12-01 (the two commits published by then, image metadata included; local user name and paths, the team members' names, e-mail addresses, phone numbers, personal codes, IBANs, keys, tokens and third-party yields) confirmed this and found one detrended per-year yield anomaly (2014) in the validation report, which was removed from the files and from the branch history the same day | - |
| REQ-POS-04 | Languages and frameworks that integrate with the architecture, AGE and APIs | done | Python 3, FastAPI with OpenAPI, pydantic, STAC, the official IoTO SDK; the PWA uses standard web APIs without a build step | S3: AGE formats for alert rules and widget |
| REQ-POS-05 | Public repositories without personal data, confidential information or secrets | done | As REQ-POS-03; the repository has been public since 2026-11-30 | - |
| REQ-POS-06 | Comply with and document third-party licences | partial | `NOTICE` (Leaflet BSD-2-Clause, axe-core MPL-2.0, data licences with CC BY 4.0 links); Python dependencies in `requirements.txt` and exact versions in `constraints.txt`; no full licence inventory of the Python dependencies yet | S1: generate a licence inventory (SBOM) |

### Programming

| ID | Requirement (short) | Status v0.1 | Evidence (file / test) | Plan (Sprint) |
|---|---|---|---|---|
| REQ-PROG-07 | Python or the AGE tools supported by the platform | done | Backend and edge in Python 3; GUI as a standards-based PWA | S3: AGE components |
| REQ-PROG-08 | Code, configuration and workflows under version control | done | Git repository, public on GitHub since 2026-11-30: source code, configuration (`agroduet/config.py`, `requirements.txt`, `constraints.txt`, `Dockerfile`), tests and fixtures, validation scripts and evidence files (`validation/`); caches, local databases and `.env` files are git-ignored; third-party input data beyond the committed test fixtures are downloaded at run time and cached locally, not versioned (validation report Section 11; the state yield statistics may not be redistributed, DD-10) | S1: as REQ-DEV-04 (version control in the platform's project workspace) |
| REQ-PROG-09 | Tests demonstrating integration with the NOSTRADAMUS APIs, tools and datasets | partial | 442 tests passed (T1), including live STAC tests; T5 live STAC for both cubes; IoTO SDK, `dc.load` and M1/M4 only with mocks or fakes; the live IoTO test is skipped without credentials | S1: live IoTO, `dc.load` and real M1/M4 files; S3: integration tests on the DataHub |
| REQ-PROG-10 | No proprietary or platform-specific dependencies that prevent integration | done | All Python dependencies are open source; Open-Meteo is an external service behind a replaceable data contract; signing uses the open-source `planetary-computer` client | - |

### Development environment

| ID | Requirement (short) | Status v0.1 | Evidence (file / test) | Plan (Sprint) |
|---|---|---|---|---|
| REQ-DEV-01 | Develop and test in the NOSTRADAMUS Development Environment unless agreed otherwise | planned | v0.1 was developed on a local Windows machine before platform access | S1: move development and tests to the JupyterHub / DataHub workspace |
| REQ-DEV-02 | Use the pre-integrated libraries, tools and data access of the environment | partial | Official IoTO SDK and Open Data Cube API used in code; not yet inside the environment | S1 |
| REQ-DEV-03 | Do not duplicate platform data-access mechanisms; declare additional dependencies | partial | `NostradamusStac` and `StacEOBackend` implement STAC paging and COG reads that the Cube-in-a-Box stack may already provide; they remain the lab and offline fallback, while `DatacubeEOBackend` is meant to be the operational path; extra dependencies are listed in `requirements.txt` | S1: replace duplicated functions with the platform's helpers where they cover the need |
| REQ-DEV-04 | Manage source code, notebooks, configuration and test data in the project workspace with version control | planned | - | S1 |

## 4. Questions for onboarding (Sprint 1)

1. M1: file format, class encoding (EDO levels or names), update time and spatial grid of the CDI product for
   the DLG site.
2. M4: file naming, band layout (one disease per file or per band), value scale (0-1 or 0-100), time of the
   daily update, and the growth-stage product.
3. IoT Observatory: project and collection set-up, the schemas of the DLG and Acheleia stations, whether
   re-delivered records can be de-duplicated on the server, and whether the Edge Gateway accepts MQTT from
   third-party nodes.
4. EO: which catalogue counts as the "EO Data Pipelines" interface for applications, whether CQL2 filtering
   is supported, and the credentials used inside the DataHub for protected assets.
5. Data Cube: product names and measurement names in the Germany and Cyprus cubes, and the recommended way to
   run batch jobs in the Cube-in-a-Box image.
6. Real field geometries and historical records (spray, disease, irrigation) at DLG and Acheleia.
