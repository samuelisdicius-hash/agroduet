<!-- SPDX-License-Identifier: Apache-2.0 -->
# AgroDuet v0.1 lab validation report (TRL 4)

| | |
|---|---|
| Software | AgroDuet 0.1.0 (`agroduet/__init__.py`), lab prototype |
| Report date | 2026-11-30; on 2026-12-01, after publication, the status of P4 and the wording of F2 were updated (Section 8) and a per-year yield anomaly was removed from S2 (DD-10); defect D10 was found and fixed on the same day (Section 8) |
| Evidence runs | 2026-11-30; re-run on the same day after the fixes of an independent review (Section 8.1), once more after the fixes of the defects D1-D3 and D5-D8 found by this validation (Section 8), and, for the test suite (T1) and the drought-effect replay search, after a second review (Section 8.2). The timestamp is recorded inside every evidence file |
| Prepared by | MB Synergius Lab (Lithuania) |
| Scope | Lab validation of all three tiers (edge node, cloud logic and API, PWA) on recorded and live open data |
| Not in scope | Field operation, real NOSTRADAMUS M1/M4 outputs, `dc.load` inside Cube-in-a-Box, live IoT Observatory, real users (Section 9) |

**How to read this report.** Every measured number in this report was written by a script or a test run to an
evidence file, almost always in `validation/results/` (the Sentinel-2 run statistics are in
`tests/fixtures/eo_ndvi_*.meta.json`). The tables name that file. File paths in backticks are relative to the
repository root. Images are linked relative to this file. A number that could not be traced to an evidence
file was left out. Values marked *heuristic* come from uncalibrated rules, to be calibrated with DLG/ECoE
observations in Sprint 3.

Abbreviations: CDI = Combined Drought Indicator (European Drought Observatory scheme); SPI-1/SPI-3 = Standardized
Precipitation Index over 30/90 days; POD = hit rate (probability of detection); POFD = false-alarm rate
(probability of false detection); FAR = false-alarm ratio; MAE = mean absolute error; BBCH/Zadoks = cereal
growth-stage codes; FCP/LCP = first/largest contentful paint.

---

## 1. Summary

AgroDuet fuses drought status and cereal disease risk into one daily field risk card with explainable,
economically checked actions. Version 0.1.0 was validated on one development laptop on 2026-11-30. The numbers
below are from the last run, made after the fixes of the defects that the validation found (Section 8); the test
suite (T1) and the drought-effect replay search were run once more after a second review (Section 8.2).

**What works in the lab (with evidence):**

* **Test suite.** 442 tests passed, 1 skipped (live IoT Observatory, no credentials), 0 failed. Offline,
  432 passed and the 11 network tests were skipped. Statement coverage of `agroduet/` is 91.92 %
  (6,237 of 6,785 statements). [T1]
* **Drought indicators.** AgroDuet's SPI equals an independent same-method implementation (SPI-3: maximum
  absolute difference 1.45e-13 over 12,695 days). [S1] With a rule chosen before the first run of the
  script (at least 30 days in "warning" or "alert" between 1 April and 31 July; not independently
  time-stamped), the drought class flagged all 6 documented drought years at the DLG site (2003, 2015, 2018,
  2019, 2020, 2022) and 6 of the other 29 seasons (POFD 0.21). [S2]
* **Phenology.** Against DWD station observations of 1992-2004, years never used for calibration, the
  mean absolute error is 10.4 days for stem elongation (BBCH 31, n = 195; skill 0.14 over the
  long-term-average baseline), 5.3 days for heading (BBCH 51, n = 196; skill 0.28) and 7.3 days for yellow
  ripeness (BBCH 87, n = 188; skill 0.05, bias -6.2 days). Stem elongation - the stage of the nitrogen rule
  and of the first fungicide decisions - is predicted worst. [S3]
* **Edge tier.** In 15 outage-and-crash runs of 3,456 readings each against the real API, 0 readings were
  lost and 0 duplicates were stored. After a 72-hour outage the buffer was empty a median of 34 s (simulated
  clock) after the uplink returned; with 15 % lost confirmations it took a median of 47 s (15-355 s; 328-663 s
  before the fix of D5). [T2] The edge process loads neither pandas nor numpy (fix of D6): 50 MiB resident
  memory after 3,456 readings on the laptop, 97 MiB before the fix. [T6]
* **API.** A new risk card took p95 0.578 s (200 sequential requests, cached weather, 1 worker); 0 errors in
  440 requests. [T3] All 14 checked responses, errors included, match the OpenAPI document (2 mismatches
  before the fix of D2). [T5]
* **PWA.** With the AgroDuet API serving the PWA, a reload while offline renders the saved risk card (0.11 s)
  and the start URL renders the field list (0.18 s); before the fix the page stayed on "Loading..." (D1). An
  observation queued offline reached the API exactly once, 0.29 s after reconnect. The API now sends the app
  shell gzip-compressed with `Cache-Control`: a first visit transfers 285,968 B (687,064 B before the fix of
  D7). axe-core found 0 violations of any impact in 10 scans (4 moderate before the fix of D8). [T4]
* **NOSTRADAMUS interfaces.** Live STAC discovery on the Germany and Cyprus Data Cubes (146 and 144
  Sentinel-2 items for 2024) returned the same item ids through AgroDuet's client as through raw requests.
  Against a mocked IoT Observatory server, AgroDuet's `send_data` requests are byte-identical to a direct call
  of the official SDK; its query and collection-creation requests use the SDK paths, the correct key (read,
  master) and, for the collection, a body valid against the SDK model. [T5]
* **Integration.** Eight reference risk cards (seven replays, one live card) were built with the real modules
  and passed all automatic checks (schema, no NaN, all texts translated into DE/LT/EL). In a replay search over
  1,564 cards (two rain-fed DLG fields, 1992-2025) the drought adjustment of the attainable yield changed 41 of
  7,038 fungicide decisions (0.6 %), each by one step. [Section 7]

**What failed or is open:**

* **Defects found by the validation (Section 8).** Among them: D1, the offline start of the PWA failed when the
  AgroDuet API served it (the API added `Vary: Origin` to static files and the service worker looked up its
  cache without `ignoreVary`), and D2, two OpenAPI mismatches (undeclared 404; 422 body shape). D1-D3 and D5-D8
  were fixed afterwards, each with a regression test; the re-run confirms every fix (T2, T4, T5, T6, S5). The
  evidence of the run before these fixes that Section 8 cites is kept in `validation/results/before_defect_fixes/`.
  D10, a stray "null" after the growth stage on the field cards, was found on 2026-12-01 in the field-list
  screenshots and fixed the same day with a regression test; those screenshots were taken before the fix.
* **D4 - open.** The phenology calibration temperatures were retrieved with a different Open-Meteo model
  setting and time zone than the engine uses (effect on the predicted stage dates of the demo field: mean
  absolute 0.14-0.29 days, at most 2 days). [S3]
* **Limits that remain after the fixes.** On a first visit the service worker still downloads the whole app
  shell once more, now compressed (166,022 B). [T4] In one of the five edge runs with lost confirmations the
  buffer emptied only after 355 s: the first upload after the outage made no acknowledged progress, so the
  capped back-off applied once more. [T2]
* The 34 findings of an independent review of 2026-11-30 (honesty, correctness, repository hygiene) were all
  verified and fixed on the same day, except two items that need an external step: the base-image digest,
  pinned afterwards (P3; the image has not been built), and the private vulnerability-reporting channel, which
  GitHub offers only for public repositories and which was switched on right after publication on 2026-11-30
  (P4, resolved). The evidence in this report was re-generated after both rounds of fixes (Sections 8 and 8.1).
  A second review of the defect fixes and of this report found 12 issues in texts and evidence handling,
  among them an overstated IoT Observatory claim and an evidence file older than the code it describes;
  repeating its publication check found one more (mixed line endings). All were fixed, and T1 and the
  drought-effect replay search were run once more (Section 8.2).

**Verified, but not validated:** the disease and economic decision layer (disease scores → economics →
recommendations) is covered by unit tests and a plausibility check only (S4: 5 of 9 documented statements
consistent, five of the nine taken from one general LfULG sentence; the best-documented outbreak, yellow
rust 2018 on 42 % of monitored Saxon fields, ranks 10th of 11). Edge data (events, alerts) are stored and
re-evaluated in the cloud but are **not used in the risk card and not shown in the PWA**.

**What is not validated yet:** field conditions, real M1/M4 outputs, `dc.load` inside Cube-in-a-Box, the
live IoT Observatory, Raspberry-Pi-class hardware and energy use, and real users (Section 9). Sprints 1-4
close these gaps on the way to TRL 7 (Section 10).

---

## 2. Scope and definition of TRL 4

### 2.1 Definition

NOSTRADAMUS Open Call #1 (Annex 1.1, Section 3.4 and Table 5 "Standard Horizon Europe TRL definitions")
requires applications to start at TRL 4 at least and to reach TRL 7 at least by the end of the 12-month
programme.

| TRL | Horizon Europe definition (Annex 1.1, Table 5) |
|---|---|
| 4 | Technology validated in lab |
| 5 | Technology validated in relevant environment (industrially relevant environment in the case of key enabling technologies) |
| 6 | Technology demonstrated in relevant environment (industrially relevant environment in the case of key enabling technologies) |
| 7 | System prototype demonstration in operational environment |

### 2.2 What "lab" means for AgroDuet v0.1

* **Hardware:** one laptop (Section 3). Client, server and edge node ran on the same machine over localhost.
* **Weather:** ERA5 / ERA5-Land reanalysis grid cells for the DLG site (Bernburg-Strenzfeld) and ARI Acheleia
  (Cyprus), 1991-2025, retrieved from Open-Meteo. These are model data, not field sensors. Historical dates
  are run in *replay* mode: the observed following days stand in for the forecast (perfect-forecast assumption).
* **Earth observation:** Sentinel-2 L2A over placeholder field polygons, discovered live through the
  NOSTRADAMUS Germany Data Cube STAC and read from Microsoft Planetary Computer.
* **Edge tier:** the real edge code (`agroduet/edge/`) in a separate process, fed by a deterministic
  12-channel stream (5 channels replayed from ERA5 2024, the others synthetic and seeded). Outages, lost
  acknowledgements and power loss (process kill) are simulated.
* **NOSTRADAMUS services not yet available to the applicant:** M1 and M4 outputs (mock rasters only), the
  IoT Observatory (official SDK against a mocked HTTP server) and `dc.load` in Cube-in-a-Box (fake datacube
  object). See Section 9.
* **Users:** none. The PWA was exercised by automated browser tests (installed Chrome 158, headless) and an
  automated accessibility scan.

### 2.3 Self-assessment against TRL 4

| TRL 4 element | Evidence | Status |
|---|---|---|
| Components implemented and tested individually | T1 (442 passed, 0 failed) | met |
| Components integrated and run end to end in the lab | Section 7 (eight reference cards, API smoke test, edge to API to cloud alerts, PWA on the real API) | met, with one limit: edge data are stored and re-evaluated for alerts in the cloud but not used in the risk card or shown in the PWA |
| Decision layer (disease scores → economics → recommendations) | unit tests (T1), S4 plausibility, replay search of the drought effect (Section 7.1) | verified only, not validated against field outcomes |
| Algorithms checked against references in the lab | S1 (SPI), S2 (drought years), S3 (phenology), S4 (plausibility only) | met, with the limits stated in Section 5 |
| Representative data of the primary site | ERA5 1991-2025, DWD, Sentinel-2 2020-2024 at DLG | met for reanalysis and EO; no in-situ data yet |
| NOSTRADAMUS interfaces exercised | T5: STAC live; IoTO, M1/M4 and `dc.load` mocked or untested | partly met |
| Offline-first behaviour | T2 (edge buffer and re-delivery); T4 (PWA outbox; offline reload and offline start with the API serving the PWA, which failed in the run before the defect fixes, D1, and works since the fix) | met in the lab |

Self-assessment: the prototype meets TRL 4 for its core function (the integrated risk card on lab data),
with two limits that evaluators should weigh: the edge tier's data do not yet reach the user (no edge input
to the risk card, no edge-alert view in the PWA), and the disease and economic decision layer is verified
(unit tests, plausibility check) but not validated. One item remains open at this level: the live platform
interfaces, which need onboarding credentials (Sprint 1). The offline start of the PWA via the API (D1),
which failed in the run before the defect fixes, works since the fix (T4).

### 2.4 Components in scope

| NOSTRADAMUS tier | AgroDuet component | Code | Validated by |
|---|---|---|---|
| Tier A (App-Edge) | Edge node: unit normalisation, QC flag, local alert rules, persistent ring buffer, HTTP/MQTT/IoTO transports, simulator CLI | `agroduet/edge/`, `agroduet/data/ioto.py` | T1, T2, T5, T6, Section 7 |
| Tier B (App-Logic) | Weather access, drought indicators, phenology, disease rules, M4 adapter, EO/STAC backends, fusion and economics engine, explanations (EN/DE/LT/EL), REST API with SQLite store | `agroduet/data/`, `agroduet/drought/`, `agroduet/disease/`, `agroduet/engine/`, `agroduet/api/`, `agroduet/i18n/` | T1, T3, T5, T6, S1-S6, Section 7 |
| Tier C (App-GUI) | Offline-first PWA: field list, risk card, "Why?" drawer, scouting form with outbox, settings | `pwa/` | T1 (42 PWA tests), T4, Section 7 |

---

## 3. Test environment

| Item | Value | Evidence |
|---|---|---|
| Machine | x86-64 laptop, AMD Ryzen AI 9 HX 370 (12 cores, 24 logical CPUs), 33.4 GB RAM | `validation/results/tech_t1_tests.json` (machine) |
| OS | Windows 11 (10.0.26300) | same |
| Python | CPython 3.14.3 | same |
| Key packages | numpy 2.5.5, scipy 1.18.1, pandas 3.1.1, pydantic 2.14.4, fastapi 0.165.0, pytest 9.2.0, pytest-cov 7.1.0, coverage 7.18.0, playwright 1.65.2, matplotlib 3.11.2 | `tech_t1_tests.json` (versions), `science_summary.json` (versions) |
| Browser | Installed Google Chrome 158.0.8127.37, headless, driven by Playwright | `validation/results/screenshots/real_screenshots.json` |
| Accessibility checker | axe-core 4.14.1 (SHA-256 verified) | `validation/tech/vendor/axe-core-4.14.1/VENDOR.json` |
| Live services used | Open-Meteo archive and forecast APIs; NOSTRADAMUS Germany and Cyprus Data Cube STAC; Microsoft Planetary Computer; DWD open data and Statistisches Landesamt Sachsen-Anhalt (validation references only) | evidence files of each test |
| Load during measurements | The T-scripts of the last run (after the defect fixes) ran one after another; system CPU load at the start of each T-script was recorded: 1.8 % to 2.4 %, except 14.7 % at the start of T5, which measures no timings, and 5.1 % at the start of the repeated T1 (Section 8.2), which measures only the duration of the test runs | `tech_t*.json` (machine) |

Nothing was measured on Raspberry-Pi-class hardware. Performance numbers describe this laptop only.

---

## 4. Evidence matrix

Evidence files are in `validation/results/` unless another path is given. "Descriptive" means that no pass
threshold was fixed in advance; the number is reported as measured. Values marked "before the fix" or "first
run" are from the run before the defect fixes (the re-run after the review fixes of Section 8.1); the files they
come from are kept in `validation/results/before_defect_fixes/`.

| Component | Test | Metric | Result | Pass criterion | Evidence file |
|---|---|---|---|---|---|
| Whole code base | T1 full suite, online, with coverage | passed / failed / skipped | 442 / 0 / 1 | 0 failed, 0 errors: **pass** | `tech_t1_pytest_full.txt`, `tech_t1_tests.json` |
| Whole code base | T1 statement coverage of `agroduet/` | covered statements | 91.92 % (6,237 of 6,785) | descriptive | `tech_t1_tests.json` |
| Whole code base | T1 offline (`AGRODUET_OFFLINE=1`) | passed / failed / skipped | 432 / 0 / 11 | 0 failed: **pass** | `tech_t1_pytest_offline.txt` |
| Whole code base | T1 network-marked tests only | passed / failed / skipped | 10 / 0 / 1 | 0 failed: **pass** | `tech_t1_pytest_network.txt` |
| Whole code base | T1 source tree unchanged by tests | files changed | 0 of 127 hashed | no change: **pass** | `tech_t1_tests.json` |
| Drought: SPI | S1 vs standard_precip (same method), SPI-3 | max. abs. difference | 1.45e-13 (n = 12,695 days) | < 1e-3: **pass** | `science_spi_reference.json` |
| Drought: SPI | S1 vs standard_precip, SPI-1 | max. abs. difference | 3.3e-4 (n = 12,755) | < 1e-3: **pass** | `science_spi_reference.json` |
| Drought: SPI | S1 vs climate_indices (different method) | Pearson r, MAE | SPI-3 0.990, 0.101; SPI-1 0.984, 0.133 | descriptive | `science_spi_reference.json` |
| Drought: class | S2 fast replica vs `assess_drought` | identical classes | 44 of 44 | 100 %: **pass** | `science_drought_backtest.json` |
| Drought: class | S2 vs documented drought years 1991-2025 | POD, POFD | 1.00 (6/6), 0.21 (6/29) | descriptive | `science_drought_backtest.json` |
| Drought: class | S2 vs DWD soil moisture, Bernburg (lowest 20 %) | POD, POFD | 0.67 (6/9), 0.23 (6/26) | descriptive | `science_drought_backtest.json` |
| Drought: class | S2 vs DWD Saxony-Anhalt precipitation (lowest 20 %) | POD, POFD | 0.86 (6/7), 0.21 (6/28) | descriptive | `science_drought_backtest.json` |
| Drought: soil moisture | S2 seasonal percentile vs DWD soil moisture | Spearman rho | 0.72 (n = 35) | descriptive | `science_drought_backtest.json` |
| Drought: class | S2 days in warning/alert vs detrended state wheat yield, 1996-2025 | Spearman rho | -0.46 (p = 0.010, n = 30) | descriptive | `science_drought_backtest.json` |
| Phenology | S3 vs DWD stations, 1992-2004 (out of sample) | MAE BBCH 31 / 51 / 87 | 10.4 / 5.3 / 7.3 days | descriptive | `science_phenology_dwd.json` |
| Phenology | S3 skill vs long-term-average baseline, 1992-2004 | 1 - MAE ratio | 0.14 / 0.28 / 0.05 | descriptive | `science_phenology_dwd.json` |
| Disease rules | S4 vs documented Saxon statements, 2015-2025 | consistent statements | 5 of 9 | descriptive (plausibility only) | `science_disease_plausibility.json` |
| Disease rules | S4 risk-card path vs season series | max. abs. score difference | 0.0005 (n = 110 days) | <= 0.001: **pass** | `science_disease_plausibility.json` |
| Engine (Cyprus) | S5 dry run 2019/20-2024/25 | cards built / errors | 42 / 0 | descriptive | `science_cyprus_dry_run.json` |
| Engine (Cyprus) | S5 cards of 15 November (after the assumed harvest, before sowing) | growth stage shown | no crop on 6 of 6 cards (Zadoks 92 before the fix of D3) | descriptive | `science_cyprus_dry_run.json` |
| EO / Data Cube | S6 NDVI series dlg-ww-01, 2020-2024 | acquisitions / valid / read failures | 79 / 64 / 0 | descriptive | `science_ndvi_summary.json`, `tests/fixtures/eo_ndvi_dlg-ww-01.meta.json` |
| Engine + API | Eight reference cards with the real modules | automatic checks passed | 8 of 8 | all checks: **pass** | `cards/summary.json` |
| Engine | Drought effect on fungicide decisions, replay 1992-2025, 2 rain-fed fields (1,564 cards) | decisions changed by the drought adjustment | 41 of 7,038 (0.6 %), all by one step | descriptive | `drought_decision_flips.json` |
| API | Smoke test against uvicorn | HTTP status as expected | 28 of 28 (26 x 200, 404, 422) | all as expected: **pass** | `api_smoke.txt` |
| Edge + API | 72 h run, outage hours 24-60, real API | lost / duplicates stored | 0 / 0 (3,456 readings) | 0 lost: **pass** | `edge_outage_72h_api.json` |
| Edge + API | same, restart at hour 42, 15 % lost confirmations, gzip | lost / re-deliveries | 0 / 324 (all de-duplicated) | 0 lost: **pass** | `edge_outage_72h_api_restart_ackloss.json` |
| Edge vs cloud | Alerts recomputed in the cloud vs raised on the edge | identical alert ids | 7 = 7 (both runs) | identical: **pass** | `edge_cloud_vs_local_alerts*.json` |
| Edge | T2 hard kill during outage or upload, 15 runs | lost / stored duplicates / value mismatches | 0 / 0 / 0 in every run | 0 lost, 0 duplicates: **pass** | `tech_t2_edge_resilience.json` |
| Edge | T2 integrity after kill | SQLite integrity, counter invariant | ok, held (15 runs) | **pass** | `tech_t2_edge_resilience.json` |
| Edge | T2 7-day outage, default capacity | buffer use / lost | 8.06 % / 0 | 0 lost, 0 dropped: **pass** | `tech_t2_edge_resilience.json` |
| Edge | T2 overflow with capacity 4,000 | unaccounted loss | 0 (4,064 oldest dropped and counted) | every loss counted: **pass** | `tech_t2_edge_resilience.json` |
| Edge | T2 uplink return to empty buffer, 15 % lost confirmations (simulated clock) | median (min-max) of 5 runs | 47 s (15-355 s); 617 s (328-663 s) before the fix of D5 | descriptive | `tech_t2_edge_resilience.json` |
| API | T3 200 sequential new cards | p50 / p95 latency | 0.412 s / 0.578 s | descriptive | `tech_t3_api_performance.json` |
| API | T3 load tests | non-200 responses | 0 of 440 | 0 errors: **pass** | `tech_t3_api_performance.json` |
| PWA | T4 offline reload, API as shipped | cached card rendered | yes, after 0.11 s; start URL offline 0.18 s; no HTTP 504 (first run: stayed "Loading...", D1) | card rendered: **pass** | `tech_t4_pwa.json` |
| PWA | T4 outbox after reconnect | stored copies | 1 (after 0.29 s) | exactly one: **pass** | `tech_t4_pwa.json` |
| PWA | T4 counter-check (no `Vary` on static files) | offline reload | works (0.47 s) | **pass** | `tech_t4_pwa.json` |
| PWA | T4 axe-core, 10 scans | critical / serious / moderate | 0 / 0 / 0 (moderate 4 before the fix of D8) | 0 critical, 0 serious: **pass** | `tech_t4_pwa.json`, `tech_t4_axe.json` |
| PWA | T4 first visit on slow 3G (field list) | FCP / content ready | 4.47 s / 20.52 s | descriptive | `tech_t4_pwa.json` |
| PWA | T4 app shell delivered by the API | files sent gzip-compressed / `Cache-Control` | 29 of 37 (not the 8 PNG images), 159,156 B on the wire; set on all 37 (0 of 37 and none before the fix of D7) | descriptive | `tech_t4_pwa.json` |
| PWA | T4 first visit, no throttling (field list) | bytes transferred | 285,968 B (687,064 B before the fix of D7) | descriptive | `tech_t4_pwa.json` |
| Data Cube STAC | T5 live, Germany 2024 | items, ids identical | 146, yes | > 0 and identical: **pass** | `tech_t5_interop.json` |
| Data Cube STAC | T5 live, Cyprus 2024 | items, ids identical | 144, yes | > 0 and identical: **pass** | `tech_t5_interop.json` |
| API | T5 OpenAPI document | valid, contract endpoints present | valid, 13 of 13 | **pass** | `tech_t5_interop.json`, `tech_t5_openapi.json` |
| API | T5 responses vs declared schemas (14 calls) | mismatches | 0 (first run: 2, undeclared 404 and 422 body shape, D2) | none: **pass** | `tech_t5_interop.json` |
| IoTO adapter | T5 requests vs official SDK (mocked) | shape and key checks | all true | all true: **pass** | `tech_t5_interop.json` |
| Engine | T6 CPU per risk card | first / further cards | 1.58 s / 0.53 s CPU | descriptive | `tech_t6_footprint.json` |
| Edge | T6 CPU and memory | CPU per reading / RSS after 3,456 readings | 0.117 ms / 50 MiB (97 MiB with pandas loaded, before the fix of D6) | descriptive | `tech_t6_footprint.json` |

---

## 5. Scientific validation (S1-S6)

Scripts: `validation/science/` (`run_all.py` runs all six; the recorded analysis runtimes add up to 65 s once the
downloads are cached). Headline numbers are copied by code into `validation/results/science_summary.json`. The helper code has 13 offline tests
(`validation/science/tests/test_science.py`), which are not part of the default `pytest.ini` test paths.
All six analyses were run again after the fixes of the defects D1-D3 and D5-D8 (Section 8): S1-S4 and S6 gave
results identical to the previous run (all evidence values compared); S5 changed only on its six 15 November
risk cards (fix of D3, see S5).

### S1 - SPI correctness

*Question:* does AgroDuet compute the Standardized Precipitation Index correctly?
*Method:* AgroDuet's SPI-1 and SPI-3 (gamma distribution fitted by maximum likelihood per calendar month,
calibration 1991-2020) on the DLG ERA5 series 1991-2025, compared with two open-source implementations:
`standard_precip` 2.1.0 (same design) and `climate_indices` 3.3.0 (different design: one fit per day of year,
Thom approximation, values clipped to +-3.09; AgroDuet values were clipped the same way for this comparison).

| Comparison | n days | Pearson r | MAE | Max. abs. difference | Agreement on SPI < -1 |
|---|---|---|---|---|---|
| SPI-3 vs standard_precip | 12,695 | 1.0 | 4.4e-15 | 1.45e-13 | 100 % |
| SPI-1 vs standard_precip | 12,755 | 1.0 | 4.7e-7 | 3.3e-4 | 100 % |
| SPI-3 vs climate_indices | 12,695 | 0.990 | 0.101 | 1.02 | 97.3 % |
| SPI-1 vs climate_indices | 12,755 | 0.984 | 0.133 | 1.23 | 97.2 % |

Over the calibration period 14.8 %, 6.5 % and 2.9 % of days have SPI-3 below -1, -1.5 and -2 (a standard normal
distribution gives 15.9 %, 6.7 % and 2.3 %). These shares are descriptive; daily SPI values overlap in time,
so no significance test applies.

*Interpretation:* the implementation is correct; the remaining differences to `climate_indices` come from its
different fitting design. Evidence: `validation/results/science_spi_reference.json`.

![S1 SPI comparison](results/science_spi_reference.png)

*Figure S1. SPI-1 and SPI-3 of AgroDuet against standard_precip and climate_indices, DLG ERA5 grid cell.*

### S2 - Drought detection backtest, DLG 1991-2025

*Question:* does AgroDuet's drought class identify dry growing seasons at the primary site?
*Method:* the daily drought class (EDO CDI decision table with 10-day persistence, from SPI-1, SPI-3 and the
root-zone soil-moisture percentile; no NDVI because the Sentinel-2 archive starts in 2020) for 1 April to
31 July of each year. A copy of the engine's classification was checked against `assess_drought` first
(44 of 44 sample days identical). The decision rule was chosen before the first run of the script (not
independently time-stamped: the project had no version control at the time); a season counts as a drought
season with at least 30 days in "warning" or "alert". The sensitivity table in the evidence file shows that a
45-day rule would have scored better against R1; the 30-day rule was kept. References:

* R1 - documented drought years from DWD reports and a DACH-2019 conference abstract (2003, 2015, 2018, 2019,
  2020, 2022; strict list for central Germany: 2003, 2015, 2018, 2019);
* R2 - DWD AMBAV simulated soil moisture at station 445 Bernburg/Saale (winter cereals, loamy silt, 0-60 cm),
  April-July mean below its 1991-2020 20th percentile;
* R3 - DWD Saxony-Anhalt area precipitation, April-July sum below its 1991-2020 20th percentile;
* R4 - official winter-wheat yield of Saxony-Anhalt 1996-2025 (Statistisches Landesamt Sachsen-Anhalt), linear
  detrend, anomaly below -10 %. The per-year yields are used locally but not redistributed (no consent for
  publication); only aggregate results are reported.

AgroDuet flagged 12 of 35 seasons: 2000, 2003, 2011, 2012, 2014, 2015, 2018, 2019, 2020, 2022, 2023, 2025.
No day reached "alert" (it needs a vegetation anomaly).

| Reference | Observed drought seasons | Hits / misses / false alarms | POD | POFD | FAR |
|---|---|---|---|---|---|
| R1 documented (broad) | 2003, 2015, 2018, 2019, 2020, 2022 | 6 / 0 / 6 | 1.00 | 0.21 | 0.50 |
| R1 documented (strict) | 2003, 2015, 2018, 2019 | 4 / 0 / 8 | 1.00 | 0.26 | 0.67 |
| R2 DWD soil moisture | 2015, 2016, 2017, 2018, 2019, 2020, 2021, 2022, 2025 | 6 / 3 / 6 | 0.67 | 0.23 | 0.50 |
| R3 DWD precipitation | 1991, 2000, 2003, 2018, 2019, 2020, 2022 | 6 / 1 / 6 | 0.86 | 0.21 | 0.50 |
| R4 yield shortfall (1996-2025) | 2002, 2003, 2018, 2019 | 3 / 1 / 9 | 0.75 | 0.35 | 0.75 |

Misses: against R2 AgroDuet missed 2016, 2017 and 2021; against R3 it missed 1991; against R4 it missed 2002.

Further results:

* Of the six false alarms against R1, 2000 and 2025 are dry according to DWD data (R3 and R2 respectively);
  2011 (102 warning days), 2012 (72), 2014 (55) and 2023 (36) are supported by no reference.
* The seasonal soil-moisture percentile ranks seasons like DWD's soil moisture: Spearman rho 0.72 (n = 35).
* Days in warning or alert vs detrended winter-wheat yield anomaly: Saxony-Anhalt 1996-2025 Spearman -0.46
  (p = 0.010), Pearson -0.39 (p = 0.031); Salzlandkreis 2006-2025 Spearman -0.49 (p = 0.027).
* Input check, ERA5 grid cell vs DWD rain gauge Bernburg/Saale (Nord): 1991-2020 annual mean 564.6 mm vs
  515.3 mm (ERA5 9.6 % wetter); monthly totals r = 0.84 (MAE 11.8 mm); April-July totals r = 0.72; daily
  SPI-3 r = 0.81 (MAE 0.50), 87 % agreement on SPI-3 below -1 (ERA5 1,706 days below -1, gauge 2,134).

*Interpretation:* the indicator chain finds the documented drought years at this grid cell, but it raises
warnings readily in spring (FAR 0.50 against R1, which is an upper bound because R1 lists only documented
years). The input data matter: ERA5 is wetter than the local gauge. Evidence:
`validation/results/science_drought_backtest.json`, per season: `science_drought_backtest_years.csv` (without
yield values).

![S2 drought backtest](results/science_drought_backtest.png)

*Figure S2. Days in watch/warning per season with the reference years (top left); AgroDuet vs DWD soil
moisture (top right); Spearman correlations of seasonal metrics with the detrended state yield anomaly,
aggregate values only (bottom left); ERA5 vs rain gauge (bottom right).*

### S3 - Phenology vs DWD observations

*Question:* are the predicted growth-stage dates realistic near Bernburg?
*Method:* `agroduet.disease.phenology.simulate` (photo-vernal-thermal time, operational parameters) with each
station's observed sowing date and the ERA5 temperature of the DLG grid cell, compared with DWD phenological
observations of winter wheat at 34 stations within 40 km (372 station-seasons). The thresholds were fitted on
these stations for harvest years 2005-2023 except 2018, so only 1992-2004 and 2018/2024/2025 are out of sample.
Error = predicted minus observed date.

| Subset | BBCH 31 stem elongation | BBCH 51 heading | BBCH 87 yellow ripeness |
|---|---|---|---|
| 1992-2004, never used for fitting | n 195, MAE 10.4 d, bias +0.1 d | n 196, MAE 5.3 d, bias -0.9 d | n 188, MAE 7.3 d, bias -6.2 d |
| 2018, 2024, 2025 (held out) | n 17, MAE 12.8 d, bias -2.4 d | n 18, MAE 4.4 d, bias -0.3 d | n 18, MAE 5.1 d, bias -0.1 d |
| 2005-2023 except 2018 (in sample: fit quality, not validation) | n 144, MAE 9.9 d | n 146, MAE 4.8 d | n 145, MAE 5.7 d |
| Skill vs long-term-average baseline, 1992-2004 | 0.14 (10.4 vs 12.0 d) | 0.28 (5.3 vs 7.3 d) | 0.05 (7.3 vs 7.8 d) |
| Demo field as the app shows it (sowing 8 Oct) vs yearly station median, 1992-2004 | MAE 2.5 d, bias +2.3 d | MAE 1.6 d, bias -0.7 d | MAE 5.4 d, bias -5.4 d |

*Interpretation:* heading is predicted within about a week; stem elongation has large scatter (MAE 10-13 days)
and little skill over the baseline; yellow ripeness comes about 6 days too early in 1992-2004. All stations use
the temperature of one grid cell. Evidence: `validation/results/science_phenology_dwd.json`,
`science_phenology_dwd_errors.csv`.

![S3 phenology](results/science_phenology_dwd.png)

*Figure S3. Predicted vs observed day of year per station-season (top) and the demo field vs the yearly
station median (bottom), winter wheat.*

### S4 - Disease-risk plausibility, 2015-2025 (not a field validation)

*Question:* do the transparent infection-condition rules rank seasons plausibly?
*Method:* the disease rules for the winter-wheat demo field dlg-ww-01, 1 April to 30 June of each year,
through the same code path as the API time series. No disease observations from DLG or Saxony-Anhalt were
available; the only documented statements found are from Saxony's plant-protection service (LfULG).

| Result | Value |
|---|---|
| Septoria ranking (highest first) | 2024, 2025, 2016, 2017, 2021, 2023, 2022, 2019, 2015, 2018, 2020 |
| Yellow-rust ranking (highest first) | 2021, 2017, 2024, 2025, 2019, 2022, 2023, 2016, 2015, 2018, 2020 |
| Documented statements consistent with AgroDuet | 5 of 9; not consistent: septoria 2016 and 2017, yellow rust 2018 and 2019 |
| Septoria index vs leaf-wetness hours / rain days / April-June rainfall | Spearman 0.88 / 0.71 / 0.55 (n = 11 seasons) |
| Risk-card path vs season series | max. abs. difference 0.0005 (n = 110 days); vs API time series 0.001 |

*Interpretation:* the septoria index follows the leaf-wetness proxy (relative humidity at least 90 % or rain)
more than rainfall. The 5 of 9 are not independent: five of the nine scored statements (septoria 2016-2020) come
from one general LfULG sentence ("of minor importance" in recent years). Yellow rust in 2018, found on 42 % of
monitored Saxon fields according to LfULG, ranks 10th of 11 because inoculum and pathogen races are not
modelled. S4 was re-run after the fix of the wet-spell event dating (Section 8.1): rankings, the 5 of 9 and
the consistency checks are unchanged. The rules are heuristics, to be calibrated with
DLG/ECoE observations in Sprint 3; in the programme, NOSTRADAMUS M4 outputs replace them where available.
Evidence: `validation/results/science_disease_plausibility.json`, `science_disease_seasons.csv`, sources in
`validation/science/reference_disease_years.json`.

![S4 disease plausibility](results/science_disease_plausibility.png)

*Figure S4. Seasonal septoria and yellow-rust indices, daily scores of the highest and lowest septoria season,
and the septoria driver check.*

### S5 - Cyprus dry run, 2019/20-2024/25 (not a validation)

*Question:* does the engine run unchanged at the secondary (digital replication) site, and what needs
recalibration?
*Method:* drought class, phenology and disease rules for field ach-wb-01 (ARI Acheleia, Paphos), November-May,
and a risk card on the 15th of each month.

* The ERA5 grid cell (34.80 N, 32.40 E) gets 340 mm/yr (1991-2020), 89.6 % of it in October-March; the site
  note in `agroduet/config.py` says 420 mm/yr.
* Drought classes are mostly "normal": 0-48 "watch" days per season; "warning" only in 2024/25 (47 days). The
  2020/21 season had 239.7 mm (November-May) and 48 watch days but no warning day, because the indicators are
  relative to the local record.
* Predicted heading 4-23 April, yellow ripeness 12-24 May (German thresholds; not validated in Cyprus).
* 42 risk cards, 0 errors; overall level low 20, moderate 13, high 9; 3 fungicide recommendations, all for
  powdery mildew. Every card carries `limit.phenology_not_validated_site`.
* The six 15 November cards fall between the assumed harvest and the sowing date of the field (20 November).
  Since the fix of D3 they report no crop (Zadoks 0, `gs.no_crop`) with a single `no_action` item and
  `limit.harvest_assumed`; before the fix they showed the previous season's crop at Zadoks 92 with a "do not
  treat" fungicide check for net blotch (`engine_cards_15th_of_month` in the evidence file and, before the fix,
  in `validation/results/before_defect_fixes/science_cyprus_dry_run.json`).

*Interpretation:* the software transfers; the agronomy does not yet. Phenology, disease temperature windows,
FAO-56 crop stages and economics need recalibration with ARI/ECoE data. Evidence:
`validation/results/science_cyprus_dry_run.json`, `science_cyprus_seasons.csv`.

![S5 Cyprus dry run](results/science_cyprus_dry_run.png)

*Figure S5. Rain regime, drought classes per season and disease-rule output, ach-wb-01.*

### S6 - Sentinel-2 NDVI of the demo field

*Question:* what does the Data Cube NDVI series of the demo field contain, and can it support the drought
class?
*Method:* summary of the committed B3 fixture `tests/fixtures/eo_ndvi_dlg-ww-01.csv`, produced live from the
NOSTRADAMUS Germany Data Cube (`s2_l2a`) for 2020-01-01 to 2024-12-31 with a 40 % scene cloud filter. The live
run found 877 STAC items, 444 with a footprint covering the field, 354 unique acquisitions and 79 passing the
cloud filter; all 79 were read (0 failures), requesting 78.8 MB in 474 HTTP range requests
(`tests/fixtures/eo_ndvi_dlg-ww-01.meta.json`).

* 64 of 79 acquisitions are valid (81 %); valid scenes per year 13 / 11 / 13 / 10 / 17 (2020-2024); no valid
  October scene; median gap 15 days, longest gap 165 days, 26 gaps longer than 16 days.
* An NDVI anomaly can be computed for 43 of 64 valid scenes. Seasonal peaks reach 0.73-0.90.
* 2022 peaks on 25 June after bare soil in April to mid-May, which is not a winter-cereal profile: the
  placeholder polygon most likely contains a crop rotation.
* The 2018 drought cannot be covered: the Data Cube's Sentinel-2 collection starts in January 2020.

*Interpretation:* the EO pipeline works end to end, but the short record (at most 5 reference years) and the
placeholder geometry limit the anomaly. None of the eight reference cards (Section 7) received an NDVI anomaly.
Evidence: `validation/results/science_ndvi_summary.json`.

![S6 NDVI](results/science_ndvi_summary.png)

*Figure S6. Field-mean NDVI per acquisition of the demo parcels, NOSTRADAMUS Germany Data Cube.*

---

## 6. Technical validation (T1-T6)

Scripts: `validation/tech/` (`run_all.py` runs T2-T6 and then T1; `summarize.py` compiles
`validation/results/tech_summary.json` with the method and evidence file of every number). All T-scripts were
re-run after the review fixes of 2026-11-30 and once more, in the order T2-T6, T1, after the fixes of the defects
D1-D3 and D5-D8 (Section 8); the tables below show this last run. T6 was then repeated once with a corrected
measurement harness (see T6) and `tech_summary.json` compiled again. T1 was repeated once more after a second
review, with the start time of each pytest run now recorded correctly in the log headers (Section 8.2), and
`tech_summary.json` compiled again; the counts and the coverage did not change. Values of the run before the
defect fixes (the re-run after the review fixes; "first run" below) are named as such; their files are in
`validation/results/before_defect_fixes/`. The lab scripts open the edge endpoints with `AGRODUET_EDGE_AUTH=off`
(localhost only).

### T1 - Test suite

| Run | Command | Result | Evidence |
|---|---|---|---|
| Full, online, with coverage | `python -m pytest -q --cov=agroduet --cov-report=term` | 442 passed, 1 skipped, 0 failed (121.58 s) | `tech_t1_pytest_full.txt` |
| Network-marked only | `python -m pytest -q -m network` | 10 passed, 1 skipped, 432 deselected | `tech_t1_pytest_network.txt` |
| Offline | `AGRODUET_OFFLINE=1 python -m pytest -q` | 432 passed, 11 skipped (all network tests: 7 in `tests/`, 4 real-API tests in `pwa/tests`) | `tech_t1_pytest_offline.txt` |

* The single online skip is `tests/test_ioto.py:441` (live IoT Observatory; credentials are issued at onboarding).
* Statement coverage 91.92 % (no branch coverage). Selected modules: `engine/fusion.py` 88.5 %,
  `engine/timeseries.py` 78.7 %, `api/main.py` 91.5 %, `api/store.py` 94.6 %, `edge/rules.py` 98.7 %,
  `edge/node.py` 90.3 %, `drought/indicators.py` 95.1 %, `disease/rules.py` 97.1 %, `disease/thresholds.py`
  98.3 %.
* The suite includes 42 PWA tests (`pwa/tests`): static checks, Playwright tests with the installed Chrome, and
  tests against the real API. Browser tests are skipped when neither Chrome nor Edge can be launched. They write
  their screenshots to a temporary folder (evidence images only with `AGRODUET_WRITE_EVIDENCE=1`).
* The 14 tests added with the defect fixes are regression tests of D1-D3 and D5-D8 (Section 8).
* 127 files under `agroduet/`, `tests/`, `pwa/`, `docs/` were hashed before and after the runs: 0 changed.

### T2 - Edge resilience (Tier A)

*Method:* the real `EdgeNode`, `RingBuffer` (SQLite, WAL) and `HttpTransport` (gzip) in a separate process,
sending to the real API (uvicorn, localhost). Each run: 3,456 readings (12 channels, 15-minute interval, 72 h)
with an uplink outage. Three set-ups with 5 seeds each: P1 = hard process kill at 35.25-39.75 h of data with
15 % lost acknowledgements; P1-clean = the same with no lost acknowledgements; P2 = kill during the backlog upload.
The API store was audited per (device, sequence number) against the deterministic stream.

| Metric | Result |
|---|---|
| Readings lost | 0 in all 15 runs |
| Duplicates stored / value mismatches | 0 / 0 in all 15 runs |
| Re-deliveries reported by the API as duplicates | P1: 500, 1000, 1000, 1000, 456; P2: 1500, 1500, 1500, 1500, 500 |
| Integrity after kill | SQLite `integrity_check` ok; appended = acknowledged + pending + dropped held; local alerts equal an uninterrupted run (7 alerts) and the cloud-recomputed alerts |
| Backlog upload, wall clock (3,456 readings, batches of 500) | 15 % lost acknowledgements: median 0.530 s (0.497-0.578); none lost: median 0.540 s |
| Uplink return to empty buffer (simulated clock) | none lost: median 34 s (13-56 s); 15 % lost: median 47 s (15-355 s), before the fix of D5 median 617 s (328-663 s). In the 355 s run the first attempt after the outage made no acknowledged progress (its first confirmation was lost), so the back-off, still at its 300 s cap from the outage, applied once more |
| Ingest cost per reading (normalise, local rules, SQLite commit) | p50 0.079-0.083 ms, p95 0.338-0.348 ms |
| gzip JSON per device-day, 11-variable station | 35,013 B in 500-reading batches; 34,416 B as one daily batch; 60,509 B as one request per 15-minute record; raw JSON 217,016 B |
| 7-day outage, default capacity 100,000 | 8,064 readings buffered (8.06 % of capacity, about 86.8 days of 12-channel data); 0 lost, 0 dropped; files at peak 7,278,216 B |
| Overflow test, capacity 4,000 | 4,064 oldest readings dropped and counted; the API received exactly the newest 4,000 |

*Limits:* outages and back-off use a simulated clock; uploads ran over localhost, not a rural link. Power loss
is a process kill. With `synchronous=NORMAL` in WAL mode, SQLite documents that the last transactions may roll
back after an OS crash or real power cut; that case was not simulated. Evidence:
`validation/results/tech_t2_edge_resilience.json`.

### T3 - API performance (Tier B)

*Method:* httpx client against uvicorn (`agroduet.api.main:app`, 1 worker) on localhost with
`AGRODUET_OFFLINE=1` (weather from the on-disk cache); 4 fields x 50 replay dates in 2018-2025.

| Scenario | Result |
|---|---|
| 200 sequential new cards | p50 0.412 s, p95 0.578 s, max 0.723 s; 2.49 requests/s; 200 of 200 valid RiskCard JSON (8.1-19.8 KB) |
| 20 concurrent new cards | p50 7.07 s, p95 7.47 s; all 20 done in 7.48 s (2.68 requests/s) |
| Repeat requests (in-process cache) | 200 sequential: p50 1.1 ms, p95 2.0 ms; 20 concurrent: p95 16.9 ms |
| Errors | 0 non-200 of 440 requests |
| Cold start (5 restarts) | `/health` answers after median 1.34 s; first card for the DLG site median 1.57 s (max 1.59 s); first card for the Cyprus site 0.50 s |

*Limits:* one worker computes new cards one after another; several workers were not tested, and the card
cache is per process. The network cold start (empty cache, about one archive request per year since 1991 per
site) was not measured. Evidence: `validation/results/tech_t3_api_performance.json`.

### T4 - PWA (Tier C)

*Method:* installed Chrome 158 (headless) against the real API; network throttling with the Chrome DevTools
Protocol ("Slow 3G" profile: 2,000 ms latency, 50,000 B/s); axe-core 4.14.1 injected after each view rendered.

| Check | Result |
|---|---|
| Installability | Manifest `standalone`, start URL `./#/`, 192 x 192 and 512 x 512 icons plus a maskable icon; strict Content-Security-Policy |
| App shell | 37 files, 451,599 B (282,738 B own code + 168,861 B Leaflet); 158,816 B if gzip-6 compressed |
| Delivery by the API | 29 of 37 shell files sent gzip-compressed (all but the 8 PNG images): 159,156 B on the wire instead of 451,599 B; `Cache-Control` on all 37 (`no-cache` with ETag revalidation, `public, max-age=86400` for `vendor/` and `icons/`); ETag on all 37. Before the fix of D7: 0 of 37 compressed, no `Cache-Control` |
| First visit, bytes | 285,968 B (687,064 B before the fix of D7): the page loads part of the shell and the API data, and the service worker still downloads the whole shell once more, now compressed (166,022 B) |
| First visit, slow 3G, field list (390 x 844) | FCP 4.47 s, DOMContentLoaded 11.14 s, LCP 17.94 s, all 4 field cards shown at 20.52 s (median of 3) |
| First visit, slow 3G, risk card | FCP 4.46 s, risk card rendered at 20.32 s (median of 3) |
| Repeat visit (service worker active) | The worker fetched the navigation and the 7 API data requests, no app-shell file (first run: 26 requests, among them the JS modules); on slow 3G the field list showed FCP 52 ms (2 of 3 runs recorded a paint entry, both 52 ms) and content ready 76.5 ms (median of 3) |
| Offline reload, API as shipped | **Works** (defect D1 fixed): the saved risk card renders 0.11 s after the reload, with the same growth stage as online; the start URL renders the field list offline in 0.18 s; no HTTP 504 from the service worker. First run: the page stayed on "Loading...", the service worker answered HTTP 504 for `/src/app.js` |
| Outbox, connection lost while the app is open | Observation queued offline; after reconnect stored after 0.29 s, exactly 1 copy, content matches |
| Counter-check with `Vary` removed from static files (test-only wrapper `validation/tech/t4_novary_app.py`) | Kept for comparison; it confirmed the root cause of D1 in the first run. Now the same behaviour as the API as shipped: offline reload 0.47 s, start URL 0.18 s, outbox stored after 0.27 s, same first-visit bytes |
| Accessibility (axe-core, 10 scans: field list, risk card, "Why?" drawer; EN/DE; mobile/desktop) | 0 critical, 0 serious, 0 moderate, 0 minor (first run: 4 moderate, rule `landmark-unique` on each risk-card scan, D8); items needing manual review: colour contrast and label/name checks, mostly on Leaflet map controls |

<p>
<img src="results/before_defect_fixes/shipped_offline_reload_risk_card_mobile.png" width="240" alt="First run, before the fix of D1: after the offline reload the page stays on Loading">
<img src="results/tech_t4_screenshots/novary_offline_reload_risk_card_mobile.png" width="240" alt="Re-run after the fix of D1: after the offline reload the saved risk card renders">
</p>

*Figure T4. Offline reload of the risk card while the AgroDuet API serves the PWA: first run, before the fix of
D1 (left: the page stays on "Loading...") and re-run after the fix (right: the saved card). In the re-run the
screenshot of the API as shipped was byte-identical to the counter-check screenshot shown here, so T4 kept only
one of them (`duplicate_screenshots_removed` in `tech_t4_pwa.json`).*

*Limits:* CDP throttling applies to the page, not to requests the service worker sends itself: first visits
are fully throttled; on repeat visits the shell and the data come from the service-worker caches, and the data
are revalidated in the background without throttling. Lighthouse was not run. Only Chromium-family browsers were
tested. No screen-reader test. Evidence: `validation/results/tech_t4_pwa.json`, `tech_t4_axe.json`,
`tech_t4_screenshots/`; first run: `validation/results/before_defect_fixes/`.

### T5 - Interoperability

| Check | Result |
|---|---|
| Live STAC, Germany Data Cube, `s2_l2a` 2024 over the DLG demo fields | 146 items (tile 32UPC), 73 with a footprint covering the site point, 35 with cloud cover <= 40 %; STAC 1.1.0 with 19 conformance classes; AgroDuet's `NostradamusStac` returned the identical 146 ids |
| Live STAC, Cyprus Data Cube, `s2_l2a` 2024 over ach-wb-01 | 144 items (tile 36SVD), 122 covering the site point, 108 with cloud cover <= 40 %; identical 144 ids |
| OpenAPI document (`/openapi.json`) | OpenAPI 3.1.0, 11 paths, 13 operations, 21 component schemas (19 in the first run; the fix of D2 declared the 404, 503 and 400 responses and added `EoErrorDetail` and `EoUnavailable`, the body of the Data Cube's 503); valid (openapi-spec-validator 0.9.0); all 13 API endpoints of `docs/CONTRACT.md` present |
| Responses vs declared schemas (14 calls) | All 14 match their declared status and schema: 11 success responses, the 404 for an unknown field and the two 422s (future date, malformed date). First run: the 404 was not declared and the 422 for a future date returned `{"detail": "<string>"}` while the document declares an array (defect D2, fixed) |
| IoT Observatory adapter vs official SDK 0.1.0 (mocked HTTP) | 750 events become 2 POST `send_data` requests (500 + 250 records) with the write key, byte-identical to a direct SDK call; queries use `get_data` with the read key; collection creation uses the master key and a body valid against the SDK model |

*Limits:* the live IoT Observatory was not contacted (no credentials). STAC counts cover 2024 only. Evidence:
`validation/results/tech_t5_interop.json`, `tech_t5_openapi.json`.

### T6 - Resource footprint (this laptop, not a Raspberry Pi)

| Measurement | Result |
|---|---|
| Risk card, CPU time (cached data) | first card in a fresh process 1.58 s; second 0.52 s; cards 3-12 median 0.53 s; imports 0.42 s |
| Risk card, memory | RSS 85 MiB after imports, 206 MiB after the first card; peak working set 239 MiB after 12 cards |
| Edge node | 0.117 ms CPU per reading; RSS 47 MiB after import, 50 MiB after 3,456 readings, peak 55 MiB; loads neither pandas nor numpy; third-party packages loaded: httpx, idna, pydantic with its helpers (13 MB installed). First run, before the fix of D6: 97 MiB after 3,456 readings, peak 103 MiB, with pandas and numpy loaded through the shared disease-rule thresholds (144 MB installed) |
| Sizes | `agroduet/`: 30 Python files, 618,987 B, 12,211 lines; deployable PWA folder 478,254 B; runtime dependencies 426 MB installed (Windows wheels) |

The CPU time per reading is the process CPU time of 3,456 ingests divided by their number. That clock is coarse
on this laptop (each of the 48 CPU-time measurements in the T6 file is a multiple of 15.625 ms, about 0.005 ms
per reading here), so the
change from 0.104 ms in the first run is not a measured slowdown; the wall-clock ingest cost of T2 (p50
0.079-0.083 ms per reading, first run 0.079-0.094 ms) did not increase. Harness correction: in the run after the
defect fixes, T6 first reported numpy as loaded by the edge process. The numpy import came from the measurement
helper `validation/tech/common.py`, which the edge child process imports, not from the edge code; the helper now
imports numpy only when it computes percentiles, and T6 was repeated (numbers above). As a result, numpy's import
now counts in the measured import time of the risk-card process. Evidence:
`validation/results/tech_t6_footprint.json`; first run: `validation/results/before_defect_fixes/tech_t6_footprint.json`.

---

## 7. Integration in the lab (end to end)

### 7.1 Reference risk cards

`validation/integration/build_cards.py` built eight cards (seven replays, one live card) with the real weather,
drought, phenology, disease and EO code (nothing stubbed), after the review fixes of 2026-11-30, and again after
the fixes of the defects D1-D3 and D5-D8: all card values are unchanged; only the catalogues grew from 140 to 143
keys each (the no-crop texts of D3). Every card passed all automatic checks: schema round trip, no NaN or infinity,
scores within 0-1, every emitted text key present in the EN/DE/LT/EL catalogues (143 keys each), no unresolved
placeholders, non-English texts differ from English. The cards are outputs of uncalibrated heuristics on ERA5
reanalysis; replay cards use observed weather as a perfect forecast. They are not validated decisions.

| Field, date (mode) | Growth stage | Drought class (SPI-1, SPI-3, soil-moisture percentile) | Leading actions (net benefit per ha, attainable yield) | Overall |
|---|---|---|---|---|
| dlg-ww-01, 2018-06-20 (replay) | Z75 grain filling | warning (-1.92, -1.21, 9.8) | drought scouting prompt; no fungicide for powdery mildew (-45 EUR, 7.9 t) | high |
| dlg-ww-02-irr, 2018-06-20 (replay, irrigated) | Z75 | warning (same grid cell) | drought scouting; no fungicide (-42 EUR, 9.5 t); no irrigation advice: with the assumed earlier applications the root-zone deficit (136 mm) is just below the readily available water (138 mm) | high |
| dlg-ww-02-irr, 2018-06-21 (replay, irrigated) | Z77 | warning (-1.88, -1.19, 9.3) | irrigate 30 mm now (one application; about 90 mm needed in total, next check after 3 days); drought scouting; no fungicide (-60 EUR, 8.3 t: root zone water-stressed, so the rain-fed drought penalty applies) | high |
| dlg-ww-01, 2024-05-20 (replay) | Z61 flowering | normal (-1.88, -0.49, 21.1) | treat brown rust, risk 0.67 (+43 EUR, 9.0 t); treat powdery mildew, risk 0.59 (+48 EUR) | high |
| dlg-wb-01, 2024-04-25 (replay) | Z45 booting | normal (0.78, 1.40, 56.5) | treat yellow rust, risk 0.93 (+218 EUR, 8.0 t) | high |
| ach-wb-01, 2025-02-20 (replay, Cyprus) | Z25 tillering | normal (-0.09, -0.78, 32.4) | no fungicide (-58 EUR, 2.8 t) | low |
| dlg-ww-01, 2003-06-09 (replay) | Z67 flowering | warning (-0.44, -1.35, 9.2) | brown rust, risk 0.62: borderline, scout first (+5 EUR at 7.65 t); without the drought adjustment +17 EUR at 9.0 t = "treat"; drought scouting | high |
| dlg-ww-01, 2026-11-30 (live) | Z11 emergence | warning (0.02, -0.57, 9.0) | no fungicide (-60 EUR, 8.55 t) | moderate |

Evidence: `validation/results/cards/summary.json`, the card files `cards/<field>_<date>.json` and the four-language
texts `cards/<field>_<date>.texts.json`.

Notes:

* **Cross-domain logic, what the evidence shows.** On 2018-06-20 the drought class lowers the attainable yield
  of the rain-fed field to 7.9 t/ha, but this does not change the decision: powdery mildew -45.36 EUR/ha with the
  drought adjustment vs -43.26 EUR/ha without (9.0 t/ha); both "do not treat" (`drought_effect_on_fungicide_decisions`
  in `cards/summary.json`). The 2003-06-09 card is a case in which the drought adjustment does change a decision
  (brown rust: +16.89 EUR/ha "treat" without it, +5.36 EUR/ha "borderline" with it). A replay search over 1,564
  cards of the two rain-fed DLG fields (every 4 days from 10 April to 10 July, 1992-2025; the 1991 season has no
  weather before sowing) assessed 7,038 fungicide decisions with and without the drought adjustment: it lowered
  the attainable yield on 542 cards and changed **41 decisions (0.6 %)**, always by one step (20 "treat" →
  "borderline", 21 "borderline" → "do not treat"; never "treat" ↔ "do not treat"). The largest reduction of a net
  benefit was 43.9 EUR/ha (powdery mildew, 2014-05-24, still "treat"). Evidence:
  `validation/results/drought_decision_flips.json` (`validation/integration/drought_decision_flips.py`). All of
  this follows from uncalibrated heuristics (drought penalties, loss functions, assumed expected yields). The
  search was run again on the final code, after the fixes of D1-D3 and D5-D8 (offline, 353 s; Section 8.2); its
  counts and its 41 changed decisions are the same as those of the earlier run whose file it replaced.
* **Irrigated plot.** Applied irrigation cannot be logged yet; since the review fixes the water balance assumes that
  every earlier AgroDuet advice was applied in full on the following day (four assumed applications of 30 mm
  between 26 May and 15 June 2018 before the 2018-06-21 card), one application is capped at 30 mm and no new
  advice is given while an earlier advice window is open (`limit.irrigation_assumed_applied`). Before the fix the
  same card date carried a priority-1 advice of about 155 mm that was repeated every day (Section 8.1, R14). On
  2024-05-20 each "treat" item charges a full spray pass (economics per disease, `limit.per_disease_economics`).
* NDVI from the Data Cube cache was available for the 2024 cards and is cited as a data source there, but no
  NDVI anomaly was computable for any of the eight dates, so NDVI changed no drought class.

During integration four cross-module defects were found and fixed, each with a regression test: the drought
reference period for replays before 2021 (`tests/test_engine.py`,
`test_replay_before_2021_keeps_reference_period_but_stays_causal`), the NDVI wiring of the risk card
(`test_ndvi_cache_first_live_opt_in_fixture_fallback`, `test_real_b3_ndvi_reaches_the_card_offline`,
`test_ndvi_only_counts_when_recent_enough_to_affect_the_class`), duplicated cloud alerts
(`tests/test_api.py`, `test_cloud_alerts_continue_episodes_across_batches`), and drought advice during winter
dormancy (heuristic rule: full drought weight only from Zadoks 21 to 86 and a 7-day mean of at least 5 C).

### 7.2 API smoke test

28 curl calls against uvicorn on port 8000 (`validation/integration/api_smoke.sh`, re-run after the review fixes
and again after the fixes of D1-D3 and D5-D8, with an edge token configured in the API and sent by the script):
26 returned HTTP 200, the unknown field returned 404 and the future date 422, as expected. Since the fix of D2
the 422 body has the declared validation-error shape (`{"detail": [{"loc", "msg", "type", "input"}]}`, same
message text). Evidence: `validation/results/api_smoke.txt`.

### 7.3 Edge node to API to cloud alerts

Re-run after the review fixes (seq-ordered, watermark-based cloud evaluation; token-protected upload) and again
after the fixes of D1-D3 and D5-D8 (among them D5, the back-off after partial progress, and D6, the shared
thresholds), with identical counts and alert ids. The edge simulator sent a 72-hour stream with an outage from
hour 24 to hour 60 to the real API: 3,456 readings
generated, 3,456 unique readings received, 0 lost; at most 1,728 readings waited in the buffer; 144 sync attempts
failed during the outage. A second run with a restart at hour 42, 15 % lost confirmations and gzip produced 324
re-deliveries, all counted as duplicates by the API, and 0 losses. In both runs the cloud's re-evaluation of the
uploaded readings produced the same 7 alert ids as the edge node. Evidence:
`validation/results/edge_outage_72h_api.json`, `edge_outage_72h_api_restart_ackloss.json`,
`edge_cloud_vs_local_alerts.json`, `edge_cloud_vs_local_alerts_restart_ackloss.json`.

### 7.4 PWA on the real API

14 screenshots (7 views at 390 x 844 and 1280 x 800) were taken with the PWA served by the real API, re-taken
after the review fixes and again after the fixes of D1-D3 and D5-D8: field list, two risk cards, the "Why?"
drawer, German and Lithuanian views. On every page: no untranslated text keys, no console errors, no mock-data
banner. Evidence:
`validation/results/screenshots/real_screenshots.json`. The browser-test screenshots `screenshots/pwa_*.png` were
regenerated as well (`AGRODUET_WRITE_EVIDENCE=1`), including `pwa_real_api_mobile_offline_reload.png`: the
risk card after an offline reload with the real API stopped (regression test of D1).

<p>
<img src="results/screenshots/real_mobile_field_list.png" width="200" alt="Field list, live date">
<img src="results/screenshots/real_desktop_card_dlg-ww-01_2024-05-20_why.png" width="420" alt="Why drawer of the 2024-05-20 card">
</p>

*Figure 7. Field list for 2026-11-30 (left) and the "Why?" drawer of the dlg-ww-01 card for 2024-05-20 (right),
both computed by the engine.*

The screenshots `validation/results/screenshots/pwa_mobile_*` and `pwa_desktop_*` show illustrative mock data and
are not evidence of model output. Every one of them shows the app's fixed "MOCK DATA – not model output" label
(the browser test asserts the label is inside the viewport before each shot). Before the review fixes, seven of
them were viewport shots of scrolled views in which the mock banner at the top was out of view and nothing marked
the data as mock (R1).

---

## 8. Defects and open issues (status at 2026-11-30)

The table describes each defect as found; its numbers come from the run before the defect fixes (the re-run after
the review fixes of Section 8.1), whose files are kept in `validation/results/before_defect_fixes/` (abbreviated
`before/` below). The Status column gives the fix and the evidence of the re-run after it. Each code fix has a regression test that fails on the code before the fix.

| ID | Finding | Impact | Evidence | Proposed fix | Status |
|---|---|---|---|---|---|
| D1 | The API adds `Vary: Origin` to every response (CORS middleware, `agroduet/api/main.py`); Chrome sends `Origin` with module-script requests but the service worker's precache requests have none; `pwa/sw.js` (`shellStrategy`) calls `caches.match(req)` without `ignoreVary`. | Offline start of the PWA failed when the API served it (the page stayed on "Loading...", HTTP 504 for `/src/app.js`); repeat visits re-fetched the modules (26 vs 8 service-worker requests). | T4 before the fix: `before/tech_t4_pwa.json`, `before/shipped_offline_reload_risk_card_mobile.png` | `caches.match(req, {ignoreVary: true})` in `shellStrategy` plus a service-worker version bump, and/or CORS only on `/api/*`; add a `Vary` header to the PWA's own offline test. | **fixed**: `ignoreVary` for the app shell (service-worker version `0.1.0-20261130.4`), CORS on `/api/*` only, the development server sends `Vary: Origin`; regression tests in `tests/test_api.py`, `pwa/tests/test_pwa_offline.py`, `pwa/tests/test_pwa_real_api.py`. T4 re-run: card rendered 0.11 s after the offline reload, start URL 0.18 s, no 504; repeat visit 8 service-worker requests, no shell file (`tech_t4_pwa.json`) |
| D2 | The OpenAPI document does not declare the 404 for an unknown field; the 422 for a future date returns a string `detail` while an array is declared. | Generated clients may fail to parse these errors. | T5 before the fix: `before/tech_t5_interop.json` | Declare both responses with their real schemas. | **fixed**: 404, 503 and 400 declared with their bodies; every 422 has the declared validation-error body (message unchanged); test `tests/test_api.py::test_error_responses_match_the_openapi_document`. T5 re-run: 0 mismatches in 14 calls (`tech_t5_interop.json`) |
| D3 | Between harvest and the next sowing the risk card reports the previous season's crop as Zadoks 92. Example: every 15 November card of ach-wb-01 (sowing 20 November) shows Zadoks 92. The time-series endpoint hides this; the risk card does not. | Misleading growth stage between harvest and sowing. | `before/science_cyprus_dry_run.json` (`engine_cards_15th_of_month`) | Apply the post-ripeness rule of `engine/timeseries.py` in `fusion.build_risk_card`. | **fixed**: one rule for card and time series (harvest assumed 14 days after Zadoks 92, `agroduet/engine/fusion.py`); until the next sowing the card shows no crop (`gs.no_crop`, Zadoks 0) and only a `no_action` note; tests in `tests/test_engine.py`. S5 re-run: no crop on all six 15 November cards (`science_cyprus_dry_run.json`); reference cards unchanged |
| D4 | The phenology calibration temperatures were retrieved with a different Open-Meteo model setting and time zone than the engine uses. | Effect on predicted stage dates of the demo field: mean absolute 0.14-0.29 days, maximum 2 days. | `science_phenology_dwd.json` (temperature_input_sensitivity) | Re-fetch the calibration file with `era5_seamless` and fixed UTC+1, then re-run the calibration. | open (needs a re-calibration; planned for Sprint 1) |
| D5 | `EdgeNode.sync` counts a call as failed although earlier batches in the same call were acknowledged, so the back-off stays at its 300 s cap after a long outage. | With 15 % lost confirmations the buffer emptied 328-663 s (simulated) after the uplink returned instead of 13-56 s; no data loss. | T2 before the fix: `before/tech_t2_edge_resilience.json` | Reset or shorten the back-off when a call made progress. | **fixed**: a failed call that made progress restarts the back-off at its base delay; test `tests/test_edge.py::test_backoff_restarts_at_base_when_a_failed_call_made_progress`. T2 re-run: median 47 s (15-355 s); in the 355 s run the first attempt made no acknowledged progress, so the capped back-off applied once (`tech_t2_edge_resilience.json`) |
| D6 | The edge rule engine imports the cloud disease module, which loads pandas. | Edge process 97 MiB RSS; matters on Pi-class nodes. | T6 before the fix: `before/tech_t6_footprint.json` | Move the shared thresholds into a dependency-free module. | **fixed**: thresholds moved, unchanged, into `agroduet/disease/thresholds.py` (standard library only); tests in `tests/test_edge.py`. T6 re-run: neither pandas nor numpy loaded, 50 MiB after 3,456 readings (`tech_t6_footprint.json`); S4 results and the edge alert ids unchanged |
| D7 | The API serves the PWA uncompressed and without `Cache-Control`; the shell is downloaded twice on the first visit. | First visit 687,064 B: the page loads part of the uncompressed shell and the API data, and the service worker downloads the whole shell again (449,745 B); gzip-6 would make the shell 158,168 B. | T4 before the fix: `before/tech_t4_pwa.json` | Compression and caching headers for static files. | **fixed** as proposed (compression and caching headers): gzip for the shell's text files, `Cache-Control` (`no-cache` with ETag; one day for `vendor/` and `icons/`); test `tests/test_api.py::test_static_app_shell_is_compressed_and_has_cache_control`. T4 re-run: 29 of 37 files compressed, first visit 285,968 B. The double download remains: the service worker still downloads the whole shell once more on the first visit (166,022 B, compressed) |
| D8 | Two landmarks share the label "Economic check per hectare" on cards with two "treat" items. | Moderate accessibility issue (axe `landmark-unique`, 1 node on each of the 4 risk-card scans). | T4 before the fix: `before/tech_t4_axe.json` | Unique labels per recommendation. | **fixed**: each economic box is named after its recommendation (EN/DE/LT/EL); browser test with axe-core's `landmark-unique` rule in the four languages. T4 re-run: 0 violations of any impact (`tech_t4_pwa.json`, `tech_t4_axe.json`) |
| D9 | `pwa/README.md` stated the app shell as 252,954 B, less than T4 measured for the same 30 non-vendor files. | Documentation only; still under the README's 300 kB budget. | T4 (the file of the run that found D9 was not kept; the run before the defect fixes measured 280,973 B: `before/tech_t4_pwa.json`, `app_shell_on_disk.own_code_raw_bytes`) | Update the number. | fixed: `pwa/README.md` updated (R8); it states the 282,738 B of the last run (`tech_t4_pwa.json`) |
| D10 | Found on 2026-12-01, after this report, in the field-list screenshots: every field card with a risk card shows a stray "null" after the growth stage, because `pwa/src/views/fieldList.js` passed `null` to the DOM's `replaceChildren()`, which renders it as text. | Cosmetic; on every field card with a risk card, real and mock. | `screenshots/real_desktop_field_list.png`, `screenshots/real_mobile_field_list.png` and the other field-list screenshots of 2026-11-30 | Skip empty children. | **fixed** on 2026-12-01: the card uses the app's `append()` helper, which skips null; regression test `pwa/tests/test_pwa_offline.py::test_field_cards_show_no_stray_null` (fails on the code before the fix); service-worker version `0.1.0-20261201.1`. The screenshots and the T4 evidence of 2026-11-30 were not re-taken and still show the text |

Items to resolve before the repository is made public:

| ID | Finding | Action | Status |
|---|---|---|---|
| P1 | `validation/results/pytest_full.txt`, `pytest_network.txt` and `pytest_offline.txt` contained absolute local paths that include the developer's user name. | Replace or anonymise them. | resolved: `pytest_network.txt` and `pytest_offline.txt` deleted (the anonymised T1 logs `tech_t1_pytest_*.txt` cover them); `pytest_full.txt` regenerated with shortened paths |
| P2 | `science_drought_backtest_years.csv` and Figure S2 contained winter-wheat yields of the Statistisches Landesamt Sachsen-Anhalt (no consent for publication). | Remove them from the public files. | resolved: the per-year yields are written only to the local, git-ignored cache; CSV and figure contain no yield values; NOTICE and DD-10 corrected |
| P3 | No base-image digest in the `Dockerfile` (the image was never built, and no container registry was queried from the development environment). | Pin `python:3.14-slim@sha256:...` at the first build. | resolved: both `FROM` lines pin `python:3.14-slim@sha256:f57c4c23...a604`, looked up on 2026-11-30 from Docker Hub's public API (header of the `Dockerfile`); the image has still not been built |
| P4 | `SECURITY.md` points to GitHub private vulnerability reporting, which GitHub offers only for public repositories, so it cannot be enabled before publication. | Release order: push to a private repository, make it public, enable private vulnerability reporting at once and check that *Report a vulnerability* is shown. Until it is on, `SECURITY.md` asks reporters to request a private contact through an issue without details. | resolved at publication: the repository was created public and empty, the code was pushed on 2026-11-30 (19:38 UTC) and private vulnerability reporting was enabled within three minutes. Checked on 2026-12-01: the GitHub API reports it as enabled and the repository's *Security* page shows *Report a vulnerability* |

### 8.1 Independent review of 2026-11-30: findings and status

Reviewers checked v0.1.0 for honesty, correctness and repository hygiene (34 findings). All were verified; none was
rejected. The fixes were made on the same day, each correctness fix with a regression test, and the affected
evidence was re-generated (S1-S6, reference cards, API smoke test, edge runs, screenshots, T1-T6).

| ID | Lens | Finding (short) | Status and evidence |
|---|---|---|---|
| R1 | honesty | 7 of 15 mock screenshots carried no mock label | fixed: fixed "MOCK DATA" label in the app (also in the "Why?" drawer); screenshots re-taken; test asserts the label per shot |
| R2 | honesty | "Confidence" showed an uncalibrated constant (0.8) | fixed: shown as "Data completeness … % (heuristic)" in EN/DE/LT/EL with an explanation in the "Why?" drawer |
| R3 | honesty | Cross-domain claim overstated (2018 cards) | fixed: Section 7.1 and README reworded; replay search added (41 of 7,038 decisions changed); 2003-06-09 reference card |
| R4 | honesty | The "do not use to manage a crop" warning was missing in the app | fixed: permanent notice on every risk card |
| R5 | honesty | Expected yields and the Cyprus field capacity unlabelled | fixed: labelled as assumptions in `config.py`, README, PWA field facts and every card with economics (`limit.expected_yield_assumption`); values unchanged |
| R6 | honesty | requirements.txt claimed tested minimum versions | fixed: header reworded; `constraints.txt` with the tested versions |
| R7 | honesty | FAO 7-10 d figure misattributed (Table 13.2 / yellow rust) | fixed: source re-checked; moved to the leaf-rust reference; yellow-rust decay labelled heuristic |
| R8 | honesty | `pwa/README.md` outdated (axe, size, D1) | fixed: README updated; D1 also in `CITATION.cff` |
| R9 | honesty | "Pre-registered" rule not checkable | fixed: reworded to "chosen before the first run (not independently time-stamped)" in script, JSON and report |
| R10 | honesty | Phenology headline only for heading | fixed: all three stages with skill in README and Section 1 |
| R11 | honesty | TRL-4 self-assessment omitted two limits | fixed: Sections 1 and 2.3, README |
| R12 | correctness | Disease scores used hours after the card date (spell event dated to the spell end) | fixed: events dated to the hour the requirement is first met (as on the edge); regression tests on synthetic and real DLG hours; S4/S5 and cards re-run (S4 headline numbers unchanged) |
| R13 | correctness | PWA offline on the next day found no saved card | fixed: today's card requested without date; fallback to the newest saved card; browser test with the clock moved to the next day |
| R14 | correctness | Irrigation advice repeated daily (~155 mm) and inconsistent with the yield assumption | fixed: assumed-irrigation water balance, 30 mm cap, no repeat within 3 days, yield penalty when the modelled root zone is stressed; tests incl. 10 replay days of June 2018 |
| R15 | correctness | Edge and cloud alerts diverged for a late reading | fixed: cloud processes events in `seq` (ingest) order; test with an out-of-order reading |
| R16 | correctness | Cloud alert evaluation at most once | fixed: per-device watermark committed with the alerts; test with a simulated database lock and a duplicate-only retry |
| R17 | correctness | "Today" used the server date (HTTP 422 at night) | fixed: site-local date of the weather contract; tests at 22:30 and 23:30 UTC |
| R18 | correctness | False "economics defaults" caveat | fixed: one caveat per defaulted parameter; tests |
| R19 | correctness | M4 override left rule driver weights | fixed: rule drivers kept with weight 0; test |
| R20 | correctness | IoTO hourly bridge used a DST zone | fixed: fixed standard-time offset of the weather contract; test across the October clock change |
| R21 | correctness | = R3 (report lines 531-532) | fixed with R3 |
| R22 | hygiene | Restricted yield statistics in the committable tree | fixed (P2) |
| R23 | hygiene | OSM tiles loaded by default | fixed: opt-in; browser test with a fresh profile (0 tile requests) |
| R24 | hygiene | Test logs with the user name | fixed (P1) |
| R25 | hygiene | IoTO SDK not pinned, no lockfile, base image not pinned | fixed: SDK pinned to commit `068b4270`, `constraints.txt`, Dockerfile uses it (Python 3.14 base); base image pinned by digest afterwards (P3; image not yet built) |
| R26 | hygiene | Write endpoints open, no throttling, port bound to 0.0.0.0 | fixed: edge uploads and the observation listing closed without a token (lab opt-out), rate limit, month-rounded scene searches, capped STAC cache, `-p 127.0.0.1:8000:8000`; tests |
| R27 | hygiene | Unbounded input models (HTTP 500, NaN counted as duplicate) | fixed: bounds in `models.py`, safe 422 handler, duplicates counted only for existing ids; tests |
| R28 | hygiene | Body limit depended on the FastAPI version | fixed: AgroDuet middleware limits every body to 16 MB; test with a 16 MB plain body (HTTP 413) |
| R29 | hygiene | Edge credentials only in cleartext | fixed: `--mqtt-tls`/`--mqtt-ca`; credentials refused over unencrypted links to non-loopback hosts; tests |
| R30 | hygiene | API served all of `pwa/`, no security headers, floating Swagger UI | fixed: app-shell allow-list, security headers, Swagger UI 5.17.14 with SRI, `AGRODUET_API_DOCS=off`; tests |
| R31 | hygiene | Test runs overwrote evidence screenshots | fixed: temporary folder unless `AGRODUET_WRITE_EVIDENCE=1`; `edge_run*.json` git-ignored |
| R32 | hygiene | CC BY 4.0 links, Sentinel attribution, SPDX of CONTRACT.md | fixed |
| R33 | hygiene | No private channel for vulnerability reports | fixed: `SECURITY.md`; GitHub's private reporting, which can be enabled only once the repository is public, was enabled right after publication (P4, resolved) |
| R34 | hygiene | Duplicate PNGs | fixed: two duplicates deleted; T4 removes byte-identical screenshots within its own folder. Two byte-identical pairs are kept on purpose, because each copy is referenced by the evidence file of its own script: the desktop field list in EN and DE as rendered by T4 (`tech_t4_screenshots/axe_field_list_en_desktop.png`, `axe_field_list_de_desktop.png`) and by `pwa_screenshots.py` (`screenshots/real_desktop_field_list.png`, `real_desktop_de_field_list.png`) |

### 8.2 Second review of 2026-11-30: the defect fixes and this report

Two reviewers checked the fixes of D1-D3 and D5-D8 in their own runs (the PWA served by the real API in a
browser, error bodies against `/openapi.json`, no-crop cards, back-off, edge imports, landmark names), every
number of Sections 1 and 8 against the evidence files, and the publication readiness of the repository. They
confirmed the fixes; each new regression test fails on the code before its fix. They reported 12 issues in texts
and evidence handling (one of them found by both reviewers). All were verified against the code and the
evidence files; none was rejected. One more issue (F13) was found when their publication check was repeated.

| ID | Finding (short) | Status and evidence |
|---|---|---|
| F1 | Section 1, README and `docs/NOSTRADAMUS_INTEGRATION.md` called all IoT Observatory requests byte-identical to direct SDK calls; T5 compares only the `send_data` requests | fixed: the texts say what T5 checks (`send_data` byte-identical; query and collection creation on the SDK paths with the correct key, collection body valid against the SDK model; `tech_t5_interop.json`) |
| F2 | `SECURITY.md`, Section 1 and P4 disagreed on when the private reporting channel can be enabled | fixed: GitHub offers private vulnerability reporting only for public repositories; after the fix all texts gave the same release order (push to a private repository, make it public, enable the reporting at once), and `SECURITY.md` named a fallback until it was on (an issue that only asks for a private contact). P4 was resolved at publication (Section 8); since 2026-12-01 `SECURITY.md` gives no release order and keeps the fallback for the case that *Report a vulnerability* is not shown |
| F3 | R34 said that the axe/field-list screenshot pairs were no longer identical; two pairs are byte-identical | fixed: R34 corrected; both copies are kept because each is referenced by its own evidence file |
| F4 | D9 quoted a T4 size of the 30 non-vendor shell files that is in no evidence file | fixed: D9 cites `before/tech_t4_pwa.json` (280,973 B) and `tech_t4_pwa.json` (282,738 B) |
| F5 | `docs/ARCHITECTURE.md` gave 140 keys per text catalogue | fixed: 143 (`cards/summary.json`, `catalog_sizes`) |
| F6 | `drought_decision_flips.json` was generated before the last code changes of the defect fixes, and the card check that was to show that the fixes do not affect it was not saved | fixed: the replay search was run again on the final code (offline, 353 s): all counts and the 41 changed decisions are unchanged (`drought_decision_flips.json`, `generated_at` 2026-11-30T19:04:02Z) |
| F7 | The `started (UTC)` line of the three T1 logs held the time at which each run ended | fixed in `validation/tech/t1_test_suite.py` (time taken before the run); T1 run again: same counts and coverage (`tech_t1_tests.json`, `generated_at` 2026-11-30T19:12:02Z) |
| F8 | `pwa/README.md`: device scale of the full-page screenshot (1, not 2) and "37 precached files" (36 precached plus `sw.js`) | fixed |
| F9 | Section 6 (T4) called the repeat-visit FCP a median of 3 runs; only 2 runs recorded a paint entry | fixed |
| F10 | `requirements.txt` named `pytest_full.txt`, which has no coverage table, as the coverage report | fixed: `tech_t1_pytest_full.txt`, `tech_t1_tests.json` |
| F11 | `NOTICE` attributed ERA5 and Sentinel-2 only for the test fixtures, not for the values derived from them in `validation/results/` | fixed |
| F12 | "First run" meant a different run in the READMEs than in this report | fixed: the READMEs and Section 2.3 say "the run before the defect fixes" |
| F13 | Line endings: part of the text files have CRLF line endings (written on Windows), among them the vendored `leaflet.css`, whose SHA-256 a test compares with Leaflet's published SRI value (a conversion to LF would fail it), and the shell script `api_smoke.sh` | fixed: `.gitattributes` keeps the vendored files byte-identical and stores the other text files (shell scripts included) with LF; `api_smoke.sh` converted to LF. File sizes in this report were measured on the Windows working tree (Section 11) |

---

## 9. What is NOT yet validated

| Gap | Why it matters | Substitute in v0.1 | Closed in |
|---|---|---|---|
| Field conditions (in-situ sensors, a real edge node outdoors, real connectivity and power) | TRL 5-7 need the relevant and operational environment | ERA5 reanalysis; edge stream partly replayed from ERA5, partly synthetic; outages simulated on localhost | Sprints 2-4 |
| Raspberry-Pi-class hardware and energy | Annex 1.1 Section 3.7 asks for an energy trade-off of edge, cloud and mixed set-ups | CPU and memory measured on a laptop (T6); bandwidth per device-day measured (T2); no power measurement | Sprints 2-3 |
| NOSTRADAMUS M1 drought outputs | Planned primary drought layer at DLG | AgroDuet indicators (SPI, soil-moisture percentile, NDVI anomaly, water balance); M1 adapter tested on mock rasters | Sprints 1-3 |
| NOSTRADAMUS M4 disease-risk outputs | Planned primary disease layer (models are ECoE's; AgroDuet only consumes outputs) | Transparent infection-condition rules (S4 plausibility only); M4 adapter tested on mock rasters | Sprints 1-3 |
| Data Cube access with `dc.load` inside Cube-in-a-Box | Required access path for Data Cube data (Annex 1.1 Section 3.6) | STAC discovery plus signed COG range reads (tested live); `DatacubeEOBackend` tested only against a fake datacube | Sprint 1 |
| IoT Observatory with live keys | Required path for in-situ data | Adapter built on the official SDK and checked against a mocked server (T5); live test skipped | Sprint 1 (keys), Sprint 3 (data) |
| Real users (farmers, advisors) | Usability, trust and decision value | Automated browser and accessibility tests; no user test; translations not reviewed by native-speaking agronomists | Sprints 2-4 |
| Calibration of heuristics (disease weights and thresholds, loss functions, yield penalties, irrigation and nitrogen rules, confidence) | Decisions depend on them | Labelled as heuristics in code and in every card's limitations | Sprint 3 |
| Validation of the decision layer (disease scores → economics → recommendations) against field outcomes | The fungicide and irrigation advice is the product's purpose | Unit tests, S4 plausibility check, replay search of the drought effect (verified, not validated) | Sprint 3 |
| Edge data in the risk card and the PWA | Tier A should improve the user's advice | Edge events stored and alerts re-evaluated in the cloud; not used in the risk card, no edge-alert view in the PWA | Sprint 3 |
| Expected yields and soil parameters of real fields | Every avoidable loss scales with the expected yield | Assumed values in `agroduet/config.py` | Sprints 1-3 |
| Logged irrigation | The irrigated plot's water balance assumes that earlier advice was followed | Assumed-irrigation water balance; an engine parameter for a log, not yet in the API or the PWA | Sprint 2 |
| Real field geometries | NDVI and field statistics describe the polygon | Placeholder rectangles in `agroduet/config.py` | Sprint 1 |
| Cyprus parameters | Replication requires recalibration | Engine runs unchanged (S5); German parameters | Sprint 3 |
| Scaling beyond one worker; Firefox and Safari; screen readers | Operation with many users and devices | One uvicorn worker (T3); Chromium-family browsers only (T4) | Sprints 3-4 |

---

## 10. Roadmap from TRL 4 to TRL 7 (Sprints 1-4)

The programme calendar follows Annex 1.1 Section 5: Sprint 1 training (M1-M2), Sprint 2 design (M3-M4),
Sprint 3 development and validation (M5-M10), Sprint 4 demonstration and assessment (M11-M12). The TRL steps
below are the targets of the AgroDuet proposal, not results.

| Sprint | Gaps addressed | Activities | Evidence that closes the gap | TRL target |
|---|---|---|---|---|
| 1 Training (M1-M2) | `dc.load`, IoTO keys, M1/M4 access, geometries, defect D4 | Run `DatacubeEOBackend` in the NOSTRADAMUS JupyterHub (Cube-in-a-Box) and compare its NDVI with the STAC backend on the same scenes; run the live IoTO test and create the AgroDuet collection; obtain M1/M4 sample outputs and their encoding; receive real plot geometries from DLG/ECoE; re-fetch the phenology calibration temperatures and re-run the calibration (D4) | Proof-of-connection to every interface; NDVI agreement report; live IoTO test passing; M1/M4 adapters reading real files | TRL 4 confirmed on platform interfaces |
| 2 Design (M3-M4) | Users, energy budget, edge site | Co-creation with the DLG Multi-Actor Platform (v0.1 tested with users; "Why?" drivers ranked); edge hardware and power budget, field-edge position agreed with DLG; validation protocol committed to version control before data collection | Workshop records; mentor-approved design and validation protocol | - |
| 3 Development and validation (M5-M10) | Field conditions, M1/M4 outputs, calibration, Cyprus, edge vs cloud vs mixed | Edge node operating at DLG and syncing through IoTO; engine on M1, M4, Data Cube and IoTO data; back-cast of past seasons with DLG records; calibration of the heuristics; measured comparison of edge-only, cloud-only and mixed pipelines (energy, bytes, latency, availability); Cyprus replication note | Data flows verified at DLG (target M6); validation report with field data; usability tests | TRL 5 (M6), TRL 6 (M10) |
| 4 Demonstration and assessment (M11-M12) | Operational use by real users | Live decisions at stem elongation (first fungicide window, spring drought onset) on DLG fields; on-site demonstration and training; survey | Logged live decisions, participant feedback, final assessment | TRL 7 |

---

## 11. How to reproduce

From the repository root (`prototype/`), Windows paths shown; on Linux use `.venv/bin/python`.

```
# Test suite (T1); offline variant: set AGRODUET_OFFLINE=1 first
.venv/Scripts/python.exe -m pytest -q --cov=agroduet --cov-report=term
.venv/Scripts/python.exe -m pytest -q -m network

# Scientific validation S1-S6 (network needed once for the DWD and statistics downloads; cached in .cache/science)
.venv/Scripts/python.exe validation/science/run_all.py

# Technical validation T2-T6, then T1, then tech_summary.json
.venv/Scripts/python.exe validation/tech/run_all.py

# Integration: reference cards (add --offline to skip the live card), drought-effect replay search,
# API smoke test, both edge runs, alert comparisons, screenshots. The API and the clients need the same
# AGRODUET_EDGE_TOKEN (or start the API with AGRODUET_EDGE_AUTH=off for a local lab run). Start the API with an
# empty store (AGRODUET_DB_PATH set to a new file); otherwise a repeated edge run finds its readings stored already.
.venv/Scripts/python.exe validation/integration/build_cards.py
.venv/Scripts/python.exe validation/integration/drought_decision_flips.py
.venv/Scripts/python.exe -m uvicorn agroduet.api.main:app --port 8000      # in a second terminal
bash validation/integration/api_smoke.sh > validation/results/api_smoke.txt
.venv/Scripts/python.exe -m agroduet.edge.node --simulate --hours 72 --outage 24-60 --api http://127.0.0.1:8000 --out validation/results/edge_outage_72h_api.json
.venv/Scripts/python.exe validation/integration/compare_edge_alerts.py --sim validation/results/edge_outage_72h_api.json --out validation/results/edge_cloud_vs_local_alerts.json
.venv/Scripts/python.exe -m agroduet.edge.node --simulate --hours 72 --outage 24-60 --restart-at 42 --ack-loss-rate 0.15 --gzip --device-id dlg-edge-02 --api http://127.0.0.1:8000 --out validation/results/edge_outage_72h_api_restart_ackloss.json
.venv/Scripts/python.exe validation/integration/compare_edge_alerts.py --sim validation/results/edge_outage_72h_api_restart_ackloss.json --out validation/results/edge_cloud_vs_local_alerts_restart_ackloss.json
.venv/Scripts/python.exe validation/integration/pwa_screenshots.py

# Evidence images of the browser tests (screenshots/pwa_*.png; the real-API tests need the network)
AGRODUET_WRITE_EVIDENCE=1 .venv/Scripts/python.exe -m pytest -q pwa/tests
```

The browser tests write their screenshots to a temporary folder; `AGRODUET_WRITE_EVIDENCE=1` makes them write
the evidence images `validation/results/screenshots/pwa_*.png` instead. Timing results depend on the machine and
its load. File sizes (T4 app shell, T6 code size) were measured on the Windows working tree, in which part of the
text files have CRLF line endings; a checkout with LF line endings gives slightly smaller sizes (line counts are
the same).

---

## 12. Evidence index

| File (in `validation/results/`) | Produced by | Content |
|---|---|---|
| `tech_summary.json` | `validation/tech/summarize.py` | All T1-T6 headline metrics with method and evidence file |
| `tech_t1_tests.json`, `tech_t1_pytest_full.txt`, `tech_t1_pytest_network.txt`, `tech_t1_pytest_offline.txt` | `validation/tech/t1_test_suite.py` | Test runs, coverage, machine and versions, source-tree check |
| `tech_t2_edge_resilience.json` | `validation/tech/t2_edge_resilience.py` | Edge kill and outage runs |
| `tech_t3_api_performance.json` | `validation/tech/t3_api_performance.py` | API latency and cold start |
| `tech_t4_pwa.json`, `tech_t4_axe.json`, `tech_t4_screenshots/` | `validation/tech/t4_pwa.py` | PWA delivery, throttled loads, offline behaviour, accessibility |
| `tech_t5_interop.json`, `tech_t5_openapi.json` | `validation/tech/t5_interop.py` | STAC, OpenAPI, IoTO adapter |
| `tech_t6_footprint.json` | `validation/tech/t6_footprint.py` | CPU, memory, sizes |
| `science_summary.json` | `validation/science/run_all.py` | S1-S6 headline numbers |
| `science_spi_reference.*` | `validation/science/spi_reference_check.py` | S1 |
| `science_drought_backtest.*`, `science_drought_backtest_years.csv` | `validation/science/drought_backtest.py` | S2 |
| `science_phenology_dwd.*`, `science_phenology_dwd_errors.csv` | `validation/science/phenology_check.py` | S3 |
| `science_disease_plausibility.*`, `science_disease_seasons.csv` | `validation/science/disease_plausibility.py` | S4 |
| `science_cyprus_dry_run.*`, `science_cyprus_seasons.csv` | `validation/science/cyprus_dry_run.py` | S5 |
| `science_ndvi_summary.*` | `validation/science/ndvi_summary.py` | S6 |
| `cards/` | `validation/integration/build_cards.py` | Eight reference risk cards, their four-language texts and the drought effect on every fungicide decision |
| `drought_decision_flips.json` | `validation/integration/drought_decision_flips.py` | Replay search: fungicide decisions with and without the drought adjustment (run on the final code after the defect fixes, Section 7.1) |
| `api_smoke.txt` | `validation/integration/api_smoke.sh` | API smoke test |
| `edge_outage_72h_api*.json`, `edge_cloud_vs_local_alerts*.json` | `agroduet.edge.node --simulate`, `validation/integration/compare_edge_alerts.py` | Edge to API runs and alert comparison |
| `screenshots/real_*.png`, `screenshots/real_screenshots.json` | `validation/integration/pwa_screenshots.py` | PWA on the real API |
| `screenshots/pwa_*.png` | `pwa/tests` with `AGRODUET_WRITE_EVIDENCE=1` | PWA test screenshots (`pwa_mobile_*`/`pwa_desktop_*`: mock data, labelled in every image; `pwa_real_api_*`: engine output, among them `pwa_real_api_mobile_offline_reload.png`, the offline reload with the real API stopped) |
| `pytest_full.txt` | full test run after the fixes of D1-D3 and D5-D8, without coverage (the last full run is the one of T1, `tech_t1_pytest_full.txt`) | Complete pytest output (local paths shortened) |
| `before_defect_fixes/` | copies of files of the run before the defect fixes | Superseded evidence that Section 8 cites for each defect as found (T2, T4, T5, T6, S5, the summary of T1-T6 and the screenshot of the failed offline reload); see its `README.md` |
