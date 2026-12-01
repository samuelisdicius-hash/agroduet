<!-- SPDX-License-Identifier: Apache-2.0 -->
# Changelog

All notable changes to AgroDuet are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased] - review fixes and publication, 2026-11-30 to 2026-12-01

Independent reviewers checked v0.1.0 for honesty, correctness and repository hygiene on 2026-11-30. The review
fixes below were made on the same day; the version number is unchanged. The validation evidence affected by them
was re-generated (see Section 8 of the validation report). The last two sections record the publication of the
repository (the texts updated for it and the removal of a restricted value found after publication) and a defect
fixed after publication.

### Fixed - correctness

* Disease rules: a wet-spell infection event is now dated to the hour at which the spell first meets its
  required duration (as on the edge node), not to the day the spell ends. Before, the score of a day could
  change when later hours were added, so replay cards and the time series used future weather (regression tests
  on synthetic and real DLG hours).
* PWA: today's card is requested without a date (the server uses the field site's date), so its offline copy is
  found again on the next day; if none is saved, the newest saved card of the field is shown with a notice.
* API: "today" is the local date of the field site (fixed standard time of the weather contract), so the live
  card is no longer rejected as "in the future" for 1-3 hours every night.
* Irrigated plots: the FAO-56 water balance includes the assumed earlier irrigation (every earlier advice applied
  in full on the following day; a log can be passed to the engine), one application is capped at 30 mm, no new
  advice is given while an earlier advice window is open, and the drought penalty on the attainable yield is
  waived only while the modelled root zone is not water-stressed. Before, the same ~155 mm advice was repeated
  every day.
* Cloud re-evaluation of edge alerts: events are processed in the edge's ingest order (`seq`), so a reading that
  arrived late is skipped as on the edge; a per-device watermark, committed together with the alerts, repeats a
  failed evaluation on the next upload (also a duplicate-only one).
* Economics caveat: only the economic parameters that were not supplied are named as defaults (price and cost
  set in the PWA leave only the efficacy caveat).
* M4 override: the rule drivers keep weight 0, so the driver weights sum to the shown M4 score.
* IoT Observatory bridge: hourly weather uses the fixed standard-time offset of the weather contract instead of a
  daylight-saving zone (no shifted summer hours, no duplicate hour at the clock change).
* PWA layout: values in key-value rows may wrap (Lithuanian, large text widened the settings page).

### Fixed - security and hygiene

* Edge uploads and the observation listing fail closed without `AGRODUET_EDGE_TOKEN` (lab opt-out
  `AGRODUET_EDGE_AUTH=off`); per-client rate limit on observations and scene searches; scene searches rounded to
  whole months; STAC disk cache capped; container examples bind to 127.0.0.1.
* Input models bounded (ids, strings, coordinates, Zadoks, sequence numbers, finite values, timestamps
  1900-2100): out-of-range input gives HTTP 422 instead of 500; a NaN reading is no longer stored as a "duplicate".
* 16 MB body limit enforced by AgroDuet's middleware for every request body.
* Edge credentials (API token, MQTT user/password) are refused over unencrypted links to non-loopback hosts;
  new `--mqtt-tls` / `--mqtt-ca` options.
* The API serves only the PWA's app shell and sets basic security headers; `/docs` uses a pinned Swagger UI with
  Subresource Integrity (`AGRODUET_API_DOCS=off` disables it).
* OpenStreetMap tiles are opt-in (off by default).
* Official yield statistics of Saxony-Anhalt (no consent for publication) removed from the committed results;
  local test logs with absolute paths replaced by an anonymised log.
* IoT Observatory SDK pinned to its tested commit; `constraints.txt` with the tested package versions; Docker
  base image on the tested Python version (pinned by digest, see P3 below).
* Browser tests write screenshots to a temporary folder unless `AGRODUET_WRITE_EVIDENCE=1`; duplicate evidence
  images removed; `SECURITY.md`; CC BY 4.0 links and "modified Copernicus Sentinel data" attribution.

### Fixed - open defects of the validation report (Section 8: D1-D3, D5-D8, P3)

Each code fix (D1-D3, D5-D8) has a regression test that fails on the code before the fix. D4 (re-calibration of
the phenology temperatures) is still open. The lab evidence was re-generated after these fixes (see "Changed -
validation evidence" below).

* D1 - offline start of the PWA when the AgroDuet API serves it: the service worker looks up the app shell with
  `ignoreVary: true` (service-worker version `0.1.0-20261130.4`), and the API applies CORS to `/api/*` only, so
  static files no longer carry `Vary: Origin` (Chrome sends `Origin` with module-script requests but not with
  the precache requests, so the old lookup missed the precached modules). The development server now sends
  `Vary: Origin` with static files, so the PWA's own offline test covers this case; a new browser test reloads
  the risk card and the start URL offline while the real API serves the PWA.
* D2 - OpenAPI: the 404 (unknown field), the 503 (input data or NOSTRADAMUS Data Cube unavailable) and the 400
  (body declared as gzip but not gzip) are declared with their real bodies; every HTTP 422, also for a future
  date, has the declared validation-error body (`{"detail": [{"loc", "msg", "type"}]}`, message unchanged); the
  413 body is always the declared JSON (FastAPI's own body limit, which answers in plain text where it is
  supported, is no longer set; AgroDuet's middleware still limits every body to 16 MB). A test validates the
  error bodies against `/openapi.json`.
* D3 - between the assumed harvest and the next sowing the risk card reports "no crop" (`gs.no_crop`, Zadoks 00)
  instead of the previous season's crop at Zadoks 92, by the same rule as the time series (harvest assumed
  14 days after Zadoks 92, now shared in `agroduet/engine/fusion.py`); on those days the card gives no fungicide,
  irrigation, nitrogen or drought advice, only a note with the next sowing date (`rec.no_crop`,
  `limit.harvest_assumed`, EN/DE/LT/EL). Tests: ach-wb-01 on 15 November, and the card's stage day by day
  against the time series around harvest and sowing.
* D5 - edge node: a sync call that made progress (earlier batches acknowledged) before it failed restarts the
  back-off at its base delay; before, it counted as a plain failure and the back-off stayed at its 300 s cap
  after a long outage. Calls without progress still back off exponentially.
* D6 - the infection thresholds shared by the cloud disease rules and the edge node moved, with unchanged values,
  into `agroduet/disease/thresholds.py`, which imports only the standard library; the edge rule engine no longer
  imports `agroduet.disease.rules`, and an edge process loads neither pandas nor numpy (the spell-duration
  interpolation is pure Python and gives the same values as `numpy.interp`; tests compare both on a dense grid
  and check the imports in a fresh interpreter).
* D7 - the API sends the PWA's static text files gzip-compressed to clients that accept it (weak `ETag`,
  `Vary: Accept-Encoding`) and with `Cache-Control`: `no-cache` (revalidation by `ETag`) for `index.html`,
  `sw.js`, the manifest and the other unversioned files, `public, max-age=86400` for `vendor/` and `icons/`.
  Images, the mock data and the API's JSON responses are not compressed by this change.
* D8 - each economic box of a risk card is a landmark named after its recommendation ("Economic check per
  hectare: Fungicide (Brown rust)", EN/DE/LT/EL), so cards with two "treat" items no longer have two landmarks
  with the same name (browser test with axe-core's `landmark-unique` rule).
* P3 - the `Dockerfile` pins `python:3.14-slim` by digest (looked up on 2026-11-30 from Docker Hub's public API;
  the image has still not been built).

### Changed - validation evidence re-generated after the defect fixes

T2-T6, T1, S1-S6, the reference cards, the API smoke test, both edge runs with the alert comparison and the
screenshots were run again (validation report, Sections 1 and 4-8). The drought-effect replay search and T1 were
run once more after a second review (see the next section).

* T1: 442 passed, 1 skipped online; offline 432 passed, 11 network tests skipped; statement coverage 91.92 %.
* T4: with the AgroDuet API serving the PWA, the saved risk card renders 0.11 s after an offline reload and the
  start URL loads offline (D1); 29 of 37 app-shell files are sent gzip-compressed and a first visit transfers
  285,968 B instead of 687,064 B (D7; the service worker still downloads the shell a second time); axe-core
  finds no violation (D8).
* T5: all 14 checked responses match the OpenAPI document (D2).
* T2: after the outage the buffer is empty a median of 47 s (15-355 s) after the uplink returns with 15 % lost
  confirmations, instead of 328-663 s (D5).
* T6: the edge process loads neither pandas nor numpy and uses 50 MiB after 3,456 readings instead of 97 MiB
  (D6). The T6 harness imported numpy itself, which made the edge child report numpy as loaded:
  `validation/tech/common.py` now imports numpy only where it computes percentiles, and T6 was repeated.
* S5: the six 15 November cards of ach-wb-01 show no crop (D3); S1-S4 and S6 and the reference cards are
  unchanged (the text catalogues grew from 140 to 143 keys).
* The evidence files of the run before these fixes that Section 8 of the report cites are kept in
  `validation/results/before_defect_fixes/`; `validation/results/pytest_full.txt` was regenerated.

### Fixed - second review of the defect fixes and of the validation report (Section 8.2)

* IoT Observatory: the texts now say what T5 checks (`send_data` requests byte-identical to a direct SDK call;
  query and collection-creation requests on the SDK paths with the correct key, collection body valid against
  the SDK model) instead of calling every request byte-identical.
* `SECURITY.md`, the validation report (Section 1, P4) and `docs/NOSTRADAMUS_INTEGRATION.md` give the same
  release order for GitHub private vulnerability reporting, which GitHub offers only for public repositories,
  and `SECURITY.md` names a fallback until it is switched on. P4 stays open until publication.
* The drought-effect replay search was run again on the final code (same counts, same 41 changed decisions).
* Validation report: D9 cites only archived evidence; R34 states that two byte-identical screenshot pairs are
  kept; the T4 repeat-visit FCP is given for the 2 of 3 runs that recorded a paint.
* T1: the log header records the start of each pytest run (`validation/tech/t1_test_suite.py`); T1 was run again.
* Texts: `docs/ARCHITECTURE.md` gives 143 text keys per language; `pwa/README.md` gives the device scale of the
  full-page screenshot and counts 36 precached files plus `sw.js`; the READMEs say "the run before the defect
  fixes" instead of "first run"; `requirements.txt` names the coverage evidence; `NOTICE` covers the values
  derived from ERA5 and Sentinel-2 data in `validation/results/`.
* `.gitattributes`: vendored Leaflet and axe-core files stay byte-identical (tests check their SHA-256), other
  text files are stored with LF line endings; `validation/integration/api_smoke.sh` now has LF line endings.

### Fixed - honesty of texts and evidence

* Every risk card shows a permanent lab-prototype notice; "Confidence" is now "Data completeness (heuristic)".
* Mock screenshots carry a fixed "MOCK DATA - not model output" label in every image.
* Expected yields and the Cyprus field capacity are labelled as assumptions (config, README, card limitations).
* Corrected an FAO citation in the disease rules; reworded the "pre-registered" drought rule; the phenology
  headline reports all three stages; the cross-domain claim is backed by a replay search
  (`validation/integration/drought_decision_flips.py`); the TRL-4 self-assessment names the edge-data and
  decision-layer limits; `pwa/README.md` and `CITATION.cff` updated.

### Changed - publication

* The repository was published on GitHub on 2026-11-30; GitHub private vulnerability reporting was enabled
  within three minutes of the first push (P4 resolved; validation report Section 8, updated on 2026-12-01).
* On 2026-12-01 the texts that still described the unpublished repository were updated: `SECURITY.md` (the
  release order for private vulnerability reporting and the advice for copies received before publication
  removed, the way to the button simplified; an issue that only asks for a private contact remains the fallback
  if *Report a vulnerability* is not shown), `CONTRIBUTING.md`, `docs/DATA_DICTIONARY.md` (contact point,
  sensitivity level of DD-21), `docs/NOSTRADAMUS_INTEGRATION.md` (REQ-POS-01, REQ-POS-03, REQ-POS-05 and
  REQ-PROG-08 now "done") and entry F2 of the validation report.
* Validation report, S2: the detrended 2014 state wheat-yield anomaly, which had been in the text since the first
  public push, was removed on 2026-12-01 from the text and from the branch history (the commits were rewritten).
  Per-year values of the Statistisches Landesamt Sachsen-Anhalt yields and their detrended anomalies may not be
  redistributed (NOTICE, DD-10).

### Fixed - after publication

* PWA, field list: every field card with a risk card showed a stray "null" after the growth stage (defect D10,
  found on 2026-12-01 in the field-list screenshots). `views/fieldList.js` passed `null` to the DOM's
  `replaceChildren()`, which renders it as text; the card now uses the app's `append()` helper, which skips empty
  children. Regression test `pwa/tests/test_pwa_offline.py::test_field_cards_show_no_stray_null`; service-worker
  version `0.1.0-20261201.1`. The field-list screenshots in `validation/results/` were taken before the fix and
  still show the text.

## [0.1.0] - 2026-11-30

First lab prototype (TRL 4). All agronomic and economic parameters are uncalibrated heuristics.

### Added

* **Tier B - cloud logic and API**
  * Weather access to ERA5 / ERA5-Land history (`era5_seamless`) and forecasts through Open-Meteo, with an
    on-disk cache, request throttling and an offline mode that falls back to committed fixtures.
  * Drought indicators: SPI-1 and SPI-3 (gamma fit, 1991-2020 reference), root-zone soil-moisture percentile,
    Sentinel-2 NDVI anomaly, FAO-56 bucket water balance, and the European Drought Observatory CDI decision
    table with 10-day persistence; adapter for NOSTRADAMUS M1 classes.
  * Phenology (photo-vernal-thermal time) calibrated on DWD stations near Bernburg for winter wheat and
    winter barley.
  * Infection-condition rules for septoria, yellow rust, brown rust, powdery mildew, Fusarium head blight and
    net blotch, with drivers and a 3-day forecast; adapter for NOSTRADAMUS M4 rasters.
  * Earth observation: STAC client for the NOSTRADAMUS Data Cube catalogues, field NDVI from Sentinel-2 L2A
    with signed COG range reads, cloud and SCL masking and processing-baseline offsets; `datacube` backend for
    Cube-in-a-Box (untested); COG export.
  * Fusion engine: drought-adjusted attainable yield, fungicide economics with a +-10 EUR/ha decision band,
    irrigation advice for irrigated plots, nitrogen-timing and scouting prompts, M1/M4 overrides, confidence
    and overall level; replay mode for historical dates.
  * Explanations in English, German, Lithuanian and Greek (132 keys per language).
  * FastAPI REST API (OpenAPI 3.1, 13 operations) with a SQLite store for edge events, edge alerts and
    scouting observations; idempotent uploads; gzip request bodies; optional edge token; cloud re-evaluation
    of edge alerts with persisted rule state.
* **Tier A - edge node:** persistent SQLite ring buffer, local alert rules, HTTP / MQTT / IoT Observatory
  transports, at-least-once delivery with idempotent storage, simulator CLI with outages, restarts and lost
  acknowledgements.
* **NOSTRADAMUS IoT Observatory adapter** built on the official SDK 0.1.0.
* **Tier C - PWA:** field list, map, risk card, "Why?" drawer, replay date picker, scouting form with an
  IndexedDB outbox, settings (language, prices, large text, high contrast), service worker with app-shell and
  data caches.
* **Validation:** scientific checks S1-S6, technical checks T1-T6 and integration scripts with evidence files
  in `validation/results/`; [validation/VALIDATION_REPORT.md](validation/VALIDATION_REPORT.md).
* **Documentation and packaging:** README, `docs/ARCHITECTURE.md`, `docs/NOSTRADAMUS_INTEGRATION.md`,
  `docs/DATA_DICTIONARY.md`, `docs/DEPLOYMENT.md`, `docs/CONTRACT.md`, LICENSE (Apache-2.0), NOTICE,
  CITATION.cff, CONTRIBUTING; `Dockerfile` and `.dockerignore` (image not yet built).

### Fixed before the release (found during integration)

* Replays before 2021 now give the drought module the complete 1991-2020 reference period
  (`limit.replay_reference_period`).
* Risk cards now read Sentinel-2 NDVI from the on-disk cache or the committed fixture and use it only when a
  valid scene lies within the drought look-back.
* The cloud no longer stores duplicated edge alerts: rule state is kept per device across upload batches.
* Drought advice and the drought weight of the overall level are reduced outside Zadoks 21-86 or when the
  7-day mean temperature is below 5 C (heuristic).
* Translation and display fixes in the PWA (growth-stage names, units in the "Why?" drawer).

### Known issues

See Section 8 of the validation report.

* D1: the PWA cannot start offline when the AgroDuet API serves it (`Vary: Origin` on static files and a
  service-worker cache lookup without `ignoreVary`).
* D2: the OpenAPI document does not describe the 404 and 422 error responses correctly.
* D3: between harvest and the next sowing the risk card shows the previous season's crop as Zadoks 92.
* D4: the phenology calibration temperatures used a different Open-Meteo model setting (effect up to 2 days).
* D5: the edge back-off stays at its cap after partial progress.
* D6: the edge process loads pandas through the shared rule module.
* D7: the PWA shell is served uncompressed and without caching headers.
* D8: duplicate landmark labels on cards with two "treat" items.
* D9: outdated app-shell size in `pwa/README.md`.
* Before publication: anonymise local paths in three test logs (P1); obtain consent for, or remove, the
  official yield statistics in the validation results (P2).

### Not yet validated

Field conditions, real M1/M4 outputs, `dc.load` inside Cube-in-a-Box, the live IoT Observatory,
Raspberry-Pi-class hardware and energy use, real users.
