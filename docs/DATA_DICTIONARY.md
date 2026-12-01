<!-- SPDX-License-Identifier: Apache-2.0 -->
# AgroDuet data dictionary (v0.1.0)

This dictionary documents every dataset that AgroDuet v0.1.0 uses or produces, following the "Name Data
Entry" template of the NOSTRADAMUS Data Dictionary (NOSTRADAMUS Open Call #1, Annex 1.1, Section 11.1).
Section 3 gives the attribute tables of the two main structured outputs, `RiskCard` and `EdgeEvent`, as
defined in `agroduet/models.py`. Status: 2026-11-30; contact point and DD-21 updated on 2026-12-01.

Conventions used in all entries:

* **Contact point** for everything produced by AgroDuet: MB Synergius Lab, through the issue tracker of this
  public repository (security problems: see `SECURITY.md`). No personal contact data are given here.
* **MAP feedback:** no Multi-Actor Platform feedback has been collected for v0.1. The first MAP session at
  the DLG site is planned in Sprint 2.
* Times are UTC unless stated otherwise; "local standard time" means a fixed offset without daylight saving
  (UTC+1 at DLG, UTC+2 at Acheleia).
* Units follow the contract in `docs/CONTRACT.md`, Section 0.

## 1. Index

| ID | Dataset | Role | Location in the repository |
|---|---|---|---|
| DD-01 | ERA5 / ERA5-Land reanalysis via the Open-Meteo archive API | Input | `tests/fixtures/weather_*`, `tests/fixtures/disease_dlg_*`; cache in `.cache/` |
| DD-02 | Open-Meteo weather forecast | Input (live cards) | cache only |
| DD-03 | Sentinel-2 L2A, NOSTRADAMUS Germany Data Cube (`s2_l2a`) | Input | `tests/fixtures/eo_stac_item_s2_l2a.json`, `tests/fixtures/eo_s2_clip_*.tif` |
| DD-04 | Sentinel-2 L2A, NOSTRADAMUS Cyprus Data Cube (`s2_l2a`) | Input (discovery only) | `validation/results/tech_t5_interop.json` |
| DD-05 | AgroDuet field NDVI time series | Produced | `tests/fixtures/eo_ndvi_<field>.csv` + `.meta.json` |
| DD-06 | DWD phenological observations (annual reporters, winter wheat and winter barley) | Input (calibration, validation) | `tests/fixtures/disease_dwd_phenology_bernburg.csv` |
| DD-07 | DWD AMBAV soil moisture, station 445 Bernburg/Saale (Nord) | Validation reference | derived values in `validation/results/science_drought_backtest_years.csv` |
| DD-08 | DWD regional precipitation, Saxony-Anhalt | Validation reference | same |
| DD-09 | DWD daily station observations, station 445 Bernburg/Saale (Nord) | Validation reference | `validation/results/science_drought_backtest.json` |
| DD-10 | Statistisches Landesamt Sachsen-Anhalt, winter-wheat yields | Validation reference (not redistributed) | downloaded at run time; local cache only |
| DD-11 | Documented drought years and disease statements (literature-derived) | Validation reference | `validation/science/reference_drought_years.json`, `reference_disease_years.json` |
| DD-12 | NOSTRADAMUS M1 Combined Drought Indicator outputs | Planned input | - |
| DD-13 | NOSTRADAMUS M4 disease-risk rasters | Planned input | - |
| DD-14 | NOSTRADAMUS IoT Observatory in-situ streams | Planned input and output | - |
| DD-15 | AgroDuet demonstration sites and demo fields | Produced (configuration) | `agroduet/config.py` |
| DD-16 | AgroDuet risk cards (`RiskCard`) | Produced | API `GET /api/v1/fields/{id}/riskcard`; `validation/results/cards/` |
| DD-17 | AgroDuet edge events (`EdgeEvent`) | Produced | edge ring buffer; API table `edge_events` |
| DD-18 | AgroDuet edge alerts (`EdgeAlert`) | Produced | edge buffer; API table `edge_alerts` |
| DD-19 | Scouting observations (`Observation`) | Produced (by users) | PWA outbox; API table `observations` |
| DD-20 | Field indicator time series | Produced | API `GET /api/v1/fields/{id}/timeseries` |
| DD-21 | Validation evidence datasets | Produced | `validation/results/` |

## 2. Name Data Entries

### DD-01 ERA5 / ERA5-Land reanalysis via the Open-Meteo archive API

| Field | Entry |
|---|---|
| Data Source Name | ERA5 / ERA5-Land reanalysis (Open-Meteo Historical Weather API, model `era5_seamless`) |
| Description | Daily and hourly weather and soil moisture at the grid cells of the two sites. Used for SPI and soil-moisture percentiles (1991-2020 reference), the FAO-56 water balance, phenology, the disease rules (hourly temperature, humidity, rain; leaf wetness derived as relative humidity >= 90 % or rain >= 0.1 mm) and the edge simulator replay |
| Version | Open-Meteo archive API v1, `models=era5_seamless`; fixtures retrieved on 2026-11-30 (`tests/fixtures/weather_fixtures_meta.json`). The phenology calibration file `disease_dlg_daily_temp_2004_2025.csv` and the B2 disease fixtures were requested with the default model mix (`best_match`, see validation report D4) |
| Data Source Type | External; model reanalysis (not in-situ), retrieved through a web API |
| Data Format | JSON from the API; cached as gzip CSV per site and year; fixtures as CSV (index `date` or `time`) |
| Spatial and Temporal Coverage | DLG grid cell 51.80 N, 11.70 E (88 m); Acheleia grid cell 34.80 N, 32.40 E (18 m). Daily fixtures 1991-01-01 to 2025-12-31 (12,784 rows per site, no missing values). Hourly fixtures: DLG 2018-03-01 to 2018-07-31 and 2024-03-01 to 2024-07-31, Acheleia 2025-01-01 to 2025-05-31; disease fixtures DLG 2017-09-01 to 2018-08-31 and 2023-09-01 to 2024-08-31; daily temperatures 2004-09-01 to 2025-08-31. Live: up to a few days before today |
| Update Frequency | Daily at the source; AgroDuet refreshes a cached year only while it can still change |
| Responsible Partner / Data Owner | ECMWF / Copernicus Climate Change Service (ERA5, ERA5-Land); Open-Meteo.com (API) |
| Contact Point | https://open-meteo.com/ ; AgroDuet retrieval code: MB Synergius Lab |
| Licensing / Access Rights | CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/), Open-Meteo.com; contains modified Copernicus Climate Change Service information. The free Open-Meteo API is for non-commercial use; a commercial service would need a paid plan, self-hosting or NOSTRADAMUS data |
| Data Sensitivity Level | Public; no personal data |
| Accessibility | Open web API without key; fixtures in the repository |
| Units | tmin, tmax, tmean, temp, dewpoint: degC; precip: mm; rh_mean, rh: %; et0: mm (FAO-56); sm_0_7, sm_7_28, sm_28_100: m3 m-3; leaf_wet_hours: h; leaf_wet: 0/1; wind: m s-1 at 10 m |
| Coordinate Reference System | WGS 84 geographic coordinates (EPSG:4326) of the grid-cell centre; time axis in local standard time |
| Linked Core Modules | M1 (AgroDuet's drought indicators stand in until M1 outputs are available); M4 (rule-based disease risk stands in until M4 outputs are available) |
| MAP Feedback | None yet (see conventions) |
| Validation / Verification | ERA5 vs DWD rain gauge Bernburg, 1991-2020: 564.6 mm vs 515.3 mm per year (+9.6 %), monthly r = 0.84, daily SPI-3 r = 0.81 (`validation/results/science_drought_backtest.json`). Acheleia cell: 340 mm per year vs 420 mm in the site description (`science_cyprus_dry_run.json`). Daily and hourly fixtures were checked for missing values (none) |

### DD-02 Open-Meteo weather forecast

| Field | Entry |
|---|---|
| Data Source Name | Open-Meteo Forecast API (model `best_match`) |
| Description | 7-day daily and 3-day hourly forecast for live risk cards (rain outlook for irrigation and nitrogen rules, disease forecast scores, drought outlook); also fills the few most recent days that the archive does not yet contain (weather variables only, not soil moisture) |
| Version | Forecast API v1; `AGRODUET_OPEN_METEO_FORECAST_MODEL=best_match` |
| Data Source Type | External; numerical weather prediction via web API |
| Data Format | JSON from the API; kept in the on-disk cache for 3 hours |
| Spatial and Temporal Coverage | Same grid points as DD-01; today plus 7 days (daily) / 3 days (hourly) |
| Update Frequency | Several times per day at the source; AgroDuet cache lifetime 3 h (`AGRODUET_FORECAST_TTL_H`) |
| Responsible Partner / Data Owner | Open-Meteo.com (forecast models of national weather services) |
| Contact Point | https://open-meteo.com/ |
| Licensing / Access Rights | CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/); free API for non-commercial use |
| Data Sensitivity Level | Public |
| Accessibility | Open web API |
| Units | As DD-01 |
| Coordinate Reference System | EPSG:4326; local standard time |
| Linked Core Modules | M1 (outlook), M4 (forecast scores) |
| MAP Feedback | None yet |
| Validation / Verification | Not validated in v0.1. Replay cards replace the forecast by observed weather (perfect-forecast assumption, labelled `limit.replay_perfect_forecast`) |

### DD-03 Sentinel-2 L2A, NOSTRADAMUS Germany Data Cube

| Field | Entry |
|---|---|
| Data Source Name | Sentinel-2 Level-2A, collection `s2_l2a` of the NOSTRADAMUS Germany Data Cube Explorer STAC |
| Description | Surface reflectance scenes discovered through STAC; AgroDuet reads bands B04 (red), B08 (near infrared) and SCL (scene classification) over each field to compute the field NDVI (DD-05) |
| Version | STAC 1.1.0 catalogue at `https://germany-dc.nostradamus-platform.eu/explorer/stac`; ESA processing baselines in the DLG series: 02.12, 03.00, 04.00, 05.09, 05.10, 05.11 |
| Data Source Type | NOSTRADAMUS Data Cube; satellite Earth observation |
| Data Format | STAC items (JSON); assets as Cloud Optimized GeoTIFF hosted by Microsoft Planetary Computer (signed URLs) |
| Spatial and Temporal Coverage | Collection period 2020-01 to 2024-12. DLG fields: MGRS tile 32UPC, relative orbit 65 for all scenes that cover the field. 2024 over the DLG demo fields: 146 items (`validation/results/tech_t5_interop.json`) |
| Update Frequency | As indexed by the Data Cube; the archive ended on 2024-12-31 when checked |
| Responsible Partner / Data Owner | European Commission / ESA (Copernicus Sentinel-2); NOSTRADAMUS Data Cube (catalogue); Microsoft Planetary Computer (hosting) |
| Contact Point | NOSTRADAMUS Data Cube helpdesk (via onboarding) |
| Licensing / Access Rights | Copernicus Sentinel data, free, full and open; attribution "Contains modified Copernicus Sentinel data" |
| Data Sensitivity Level | Public |
| Accessibility | Public STAC catalogue; assets need Planetary Computer signing (anonymous tokens) |
| Units | Digital numbers of reflectance x 10,000 with the processing-baseline offset (BOA_ADD_OFFSET -1000 from baseline 04.00); SCL: class codes 0-11 |
| Coordinate Reference System | Scenes in UTM zone 32N (EPSG:32632) for tile 32UPC; STAC footprints and field polygons in EPSG:4326 |
| Linked Core Modules | Data Cube; M1 (a vegetation anomaly is an input of the Combined Drought Indicator) |
| MAP Feedback | None yet |
| Validation / Verification | Live discovery returned the same item ids through AgroDuet's client as through raw requests (T5); BOA offset checked on a scene indexed under baselines 03.00 and 04.00 (live test `test_live_boa_offset_between_processing_baselines`); see S6 |

### DD-04 Sentinel-2 L2A, NOSTRADAMUS Cyprus Data Cube

| Field | Entry |
|---|---|
| Data Source Name | Sentinel-2 Level-2A, collection `s2_l2a` of the NOSTRADAMUS Cyprus Data Cube Explorer STAC |
| Description | Scene discovery over the Acheleia demo field (replication site). No NDVI series computed in v0.1 |
| Version | STAC 1.1.0 catalogue at `https://cyprus-dc.nostradamus-platform.eu/explorer/stac` |
| Data Source Type | NOSTRADAMUS Data Cube; satellite Earth observation |
| Data Format | STAC items (JSON); Cloud Optimized GeoTIFF assets |
| Spatial and Temporal Coverage | Tile 36SVD; 2024 over ach-wb-01: 144 items, 108 with cloud cover <= 40 % (`tech_t5_interop.json`) |
| Update Frequency | As indexed by the Data Cube |
| Responsible Partner / Data Owner | European Commission / ESA; NOSTRADAMUS Data Cube; Microsoft Planetary Computer |
| Contact Point | NOSTRADAMUS Data Cube helpdesk |
| Licensing / Access Rights | Copernicus Sentinel data, free, full and open |
| Data Sensitivity Level | Public |
| Accessibility | Public STAC catalogue; signed asset URLs |
| Units | As DD-03 |
| Coordinate Reference System | UTM zone 36N (EPSG:32636) for tile 36SVD; footprints in EPSG:4326 |
| Linked Core Modules | Data Cube; M1 |
| MAP Feedback | None yet |
| Validation / Verification | Live discovery with identical item ids (T5) |

### DD-05 AgroDuet field NDVI time series

| Field | Entry |
|---|---|
| Data Source Name | AgroDuet field NDVI series (`eo_ndvi_<field>.csv`) |
| Description | One row per Sentinel-2 acquisition: field statistics of NDVI over valid pixels (scene classes 4 vegetation and 5 not vegetated) and provenance. Input of the NDVI anomaly in the drought class |
| Version | Algorithm `agroduet-ndvi-scl45-boa-v1`, AgroDuet 0.1.0, generated 2026-11-30 |
| Data Source Type | Derived (produced by AgroDuet from DD-03) |
| Data Format | CSV with a metadata JSON (`.meta.json`: geometry, parameters, counts, source, runtime) |
| Spatial and Temporal Coverage | Placeholder polygons dlg-ww-01 (7.5 ha) and dlg-wb-01 (5.6 ha); 2020-01-02 to 2024-12-31; 79 acquisitions each after the 40 % cloud filter (64 and 63 valid scenes) |
| Update Frequency | On demand (CLI `python -m agroduet.data.eo_backends ndvi ...`); cached per scene |
| Responsible Partner / Data Owner | MB Synergius Lab (derived data); Copernicus (source data) |
| Contact Point | MB Synergius Lab (repository issue tracker) |
| Licensing / Access Rights | Contains modified Copernicus Sentinel data; AgroDuet code Apache-2.0 |
| Data Sensitivity Level | Public |
| Accessibility | In the repository |
| Units | `ndvi_mean`, `ndvi_p10`, `ndvi_p90`, `ndvi_median`, `ndvi_std`: dimensionless (-1 to 1); `valid_fraction`: 0-1; `n_valid`, `n_pixels`: pixel counts (10 m); `cloud_cover`: % of the tile; `boa_offset`: digital numbers |
| Coordinate Reference System | Pixels read in the scene's UTM grid (EPSG:32632); field geometry in EPSG:4326 |
| Linked Core Modules | Data Cube; M1 |
| MAP Feedback | None yet |
| Validation / Verification | S6 (`validation/results/science_ndvi_summary.json`): 64 of 79 valid, anomaly computable for 43 scenes; 2022 profile not consistent with a winter cereal (crop rotation inside the placeholder polygon). Offline tests reproduce a row from committed band clips (`tests/test_stac_eo.py`) |

### DD-06 DWD phenological observations

| Field | Entry |
|---|---|
| Data Source Name | DWD Climate Data Center, phenological observations of the annual reporters, crops winter wheat (object 202) and winter barley (object 204) |
| Description | Observed dates of sowing, emergence, stem elongation (BBCH 31), heading (BBCH 51), milk ripeness (BBCH 75, wheat), yellow ripeness (BBCH 87) and harvest at stations near Bernburg. Used to calibrate the phenology thresholds (B2) and to validate them (S3) |
| Version | DWD files `PH_Jahresmelder_Landwirtschaft_Kulturpflanze_<crop>_..._hist.txt` and `..._akt.txt`, retrieved 2026-11-30 |
| Data Source Type | External; in-situ observations |
| Data Format | Semicolon-separated text from DWD; committed extract as CSV (columns `crop, station_id, station_name, lat, lon, dist_km, phase_id, bbch, phase, ref_year, harvest_year, date, quality_byte`) |
| Spatial and Temporal Coverage | Committed extract: 38 stations within 50 km of the DLG site, reference years from 2003, 3,432 rows (1,995 wheat, 1,437 barley). S3 used the full DWD files for 34 wheat stations within 40 km, harvest years 1992-2025 (cached under `.cache/science`, not committed) |
| Update Frequency | Yearly at the source |
| Responsible Partner / Data Owner | Deutscher Wetterdienst (DWD) |
| Contact Point | https://opendata.dwd.de/climate_environment/CDC/ |
| Licensing / Access Rights | CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/; DWD open-data terms of use, checked 2026-11-30) |
| Data Sensitivity Level | Public (station names and coordinates only) |
| Accessibility | Open download |
| Units | Dates (local calendar); BBCH codes; distance km |
| Coordinate Reference System | Station coordinates WGS 84 (EPSG:4326) |
| Linked Core Modules | M4 (growth stage is an input of disease risk; M4 also provides a growth-stage product) |
| MAP Feedback | None yet |
| Validation / Verification | S3 (`validation/results/science_phenology_dwd.json`): heading MAE 5.3 days on 1992-2004 out-of-sample station-seasons |

### DD-07 DWD AMBAV soil moisture, station 445

| Field | Entry |
|---|---|
| Data Source Name | DWD derived soil moisture (AMBAV), daily, station 445 Bernburg/Saale (Nord), variable BFWL_AG |
| Description | Simulated plant-available soil water under winter cereals on loamy silt (0-60 cm). Independent reference for the drought backtest (S2) |
| Version | `derived_germany_soil_daily_historical_v2_445.txt.gz`, retrieved 2026-11-30 (SHA-256 recorded in `science_drought_backtest.json`) |
| Data Source Type | External; model output driven by station data |
| Data Format | Gzip text; not committed (downloaded to `.cache/science`); seasonal means committed in `science_drought_backtest_years.csv` |
| Spatial and Temporal Coverage | Station 445 (51.82 N, 11.71 E, 85 m); seasons 1991-2025, April-July |
| Update Frequency | Daily at the source |
| Responsible Partner / Data Owner | Deutscher Wetterdienst |
| Contact Point | https://opendata.dwd.de/climate_environment/CDC/derived_germany/soil/ |
| Licensing / Access Rights | CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/) |
| Data Sensitivity Level | Public |
| Accessibility | Open download |
| Units | % of usable field capacity (% nFK) |
| Coordinate Reference System | EPSG:4326 (station point) |
| Linked Core Modules | M1 (reference for drought detection) |
| MAP Feedback | None yet |
| Validation / Verification | Used as reference R2 in S2 (AgroDuet seasonal percentile vs AMBAV: Spearman 0.72, n = 35) |

### DD-08 DWD regional precipitation, Saxony-Anhalt

| Field | Entry |
|---|---|
| Data Source Name | DWD regional averages, monthly precipitation (`regional_averages_rr_04.txt` to `_07.txt`) |
| Description | Area-mean precipitation of Saxony-Anhalt for April-July; reference R3 of the drought backtest |
| Version | Files retrieved 2026-11-30 (SHA-256 recorded in `science_drought_backtest.json`) |
| Data Source Type | External; gridded observations aggregated by state |
| Data Format | Semicolon-separated text; not committed; seasonal sums committed in `science_drought_backtest_years.csv` |
| Spatial and Temporal Coverage | Saxony-Anhalt; 1991-2025 |
| Update Frequency | Monthly |
| Responsible Partner / Data Owner | Deutscher Wetterdienst |
| Contact Point | https://opendata.dwd.de/climate_environment/CDC/regional_averages_DE/ |
| Licensing / Access Rights | CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/) |
| Data Sensitivity Level | Public |
| Accessibility | Open download |
| Units | mm |
| Coordinate Reference System | Not applicable (area means) |
| Linked Core Modules | M1 (reference) |
| MAP Feedback | None yet |
| Validation / Verification | Reference R3 in S2 (POD 0.86, POFD 0.21) |

### DD-09 DWD daily station observations, station 445

| Field | Entry |
|---|---|
| Data Source Name | DWD daily climate observations (KL), station 445 Bernburg/Saale (Nord) |
| Description | Rain-gauge precipitation; input check of ERA5 (S2) |
| Version | `tageswerte_KL_00445_18980101_20251231_hist.zip`, retrieved 2026-11-30 |
| Data Source Type | External; in-situ observations |
| Data Format | Zipped text; not committed; comparison statistics committed in `science_drought_backtest.json` |
| Spatial and Temporal Coverage | Station point; 1991-2025 used (10 missing days) |
| Update Frequency | Daily (recent files); yearly (historical files) |
| Responsible Partner / Data Owner | Deutscher Wetterdienst |
| Contact Point | https://opendata.dwd.de/climate_environment/CDC/observations_germany/climate/daily/kl/ |
| Licensing / Access Rights | CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/) |
| Data Sensitivity Level | Public |
| Accessibility | Open download |
| Units | mm per day (observation day from morning to morning) |
| Coordinate Reference System | EPSG:4326 (station point) |
| Linked Core Modules | M1 (input check) |
| MAP Feedback | None yet |
| Validation / Verification | Used to measure the ERA5 bias (+9.6 % per year, 1991-2020) |

### DD-10 Statistisches Landesamt Sachsen-Anhalt, winter-wheat yields

| Field | Entry |
|---|---|
| Data Source Name | Statistisches Landesamt Sachsen-Anhalt: "Hektarerträge Feldfrüchte nach Jahren ab 2006" and "nach Kreisen ab 2006" |
| Description | Official winter-wheat yields of Saxony-Anhalt (1996-2025) and of the Salzlandkreis district (2006-2025); reference R4 and yield correlations in S2 |
| Version | xlsx files retrieved 2026-11-30 (SHA-256 recorded in `science_drought_backtest.json`) |
| Data Source Type | External; official statistics |
| Data Format | xlsx; not committed. The per-year yields and their detrended anomalies are written only to the local, git-ignored cache (`config.CACHE_DIR/science/science_drought_backtest_years_with_yields.csv`); the committed `science_drought_backtest_years.csv` and figure contain no yield values (removed 2026-11-30) |
| Spatial and Temporal Coverage | State and district totals; 1996-2025 and 2006-2025 |
| Update Frequency | Yearly |
| Responsible Partner / Data Owner | Statistisches Landesamt Sachsen-Anhalt, Halle (Saale) |
| Contact Point | https://statistik.sachsen-anhalt.de/ |
| Licensing / Access Rights | The publisher's website terms (imprint, checked 2026-11-30) permit reuse and reproduction for private purposes and require prior consent of the office's public-relations unit for public or commercial use. **Consent has not been obtained**, so the values are not redistributed: only aggregate results (correlation coefficients, contingency counts, the list of years with a detrended shortfall below -10 %) are published. `validation/science/drought_backtest.py` re-downloads the files for a local re-run |
| Data Sensitivity Level | Public statistics; no personal data |
| Accessibility | Open download from the publisher |
| Units | dt/ha; relative anomaly (fraction) |
| Coordinate Reference System | Not applicable (administrative areas) |
| Linked Core Modules | M1 (impact reference for drought detection) |
| MAP Feedback | None yet |
| Validation / Verification | Both tables agree on the state values for 20 common years (max. difference 0.03 dt/ha, `science_drought_backtest.json`) |

### DD-11 Documented drought years and disease statements

| Field | Entry |
|---|---|
| Data Source Name | AgroDuet reference lists `reference_drought_years.json` and `reference_disease_years.json` |
| Description | Drought years documented by DWD reports and a DACH-2019 conference abstract (R1), and qualitative disease-pressure statements of the Saxon plant-protection service LfULG (S4). Statements are paraphrased with source URLs |
| Version | Compiled 2026-11-30 before the backtest was run |
| Data Source Type | Literature-derived, qualitative |
| Data Format | JSON |
| Spatial and Temporal Coverage | Central Germany / Saxony; drought years 2003-2022; disease statements 2016-2024 |
| Update Frequency | Manual |
| Responsible Partner / Data Owner | MB Synergius Lab (compilation); the cited publishers (sources) |
| Contact Point | MB Synergius Lab |
| Licensing / Access Rights | Compilation under the repository licence; the cited documents keep their own rights (not redistributed) |
| Data Sensitivity Level | Public |
| Accessibility | In the repository |
| Units | Years; qualitative pressure classes |
| Coordinate Reference System | Not applicable |
| Linked Core Modules | M1, M4 (references) |
| MAP Feedback | None yet |
| Validation / Verification | Incomplete by construction: years absent from the sources are not proven non-drought years (see validation report S2) |

### DD-12 NOSTRADAMUS M1 Combined Drought Indicator outputs (planned)

| Field | Entry |
|---|---|
| Data Source Name | NOSTRADAMUS Module M1 Drought Monitoring / Early Warning, Combined Drought Indicator |
| Description | Drought class raster for the DLG site; replaces AgroDuet's indicator class when configured (`AGRODUET_M1_TEMPLATE`) |
| Version | Not yet available to AgroDuet |
| Data Source Type | NOSTRADAMUS core-module output |
| Data Format | Assumed GeoTIFF (to be confirmed at onboarding) |
| Spatial and Temporal Coverage | DLG site (M1 primary site); not available for Cyprus according to the call documents |
| Update Frequency | To be confirmed |
| Responsible Partner / Data Owner | NOSTRADAMUS M1 module owner |
| Contact Point | NOSTRADAMUS mentors (Sprint 1) |
| Licensing / Access Rights | As agreed at onboarding |
| Data Sensitivity Level | To be confirmed |
| Accessibility | Restricted until onboarding |
| Units | Class codes (EDO levels 0-6 or names; AgroDuet's mapping in `agroduet/drought/indicators.py`, `drought_class_from_m1`) |
| Coordinate Reference System | To be confirmed |
| Linked Core Modules | M1 |
| MAP Feedback | None yet |
| Validation / Verification | Adapter tested with mock rasters only (`tests/test_engine.py`) |

### DD-13 NOSTRADAMUS M4 disease-risk rasters (planned)

| Field | Entry |
|---|---|
| Data Source Name | NOSTRADAMUS Module M4 Pest Management, daily disease-risk maps |
| Description | Daily 10 m disease-risk rasters; AgroDuet takes the field mean per disease and replaces its rule score (`AGRODUET_M4_TEMPLATE`). AgroDuet consumes the outputs only; the M4 models are proprietary to ECoE |
| Version | Not yet available to AgroDuet |
| Data Source Type | NOSTRADAMUS core-module output |
| Data Format | GeoTIFF (EPSG:4326 per the AgroDuet contract; band layout and scale to be confirmed) |
| Spatial and Temporal Coverage | M4 sites (Acheleia primary, DLG replication) |
| Update Frequency | Daily |
| Responsible Partner / Data Owner | ECoE (M4) |
| Contact Point | NOSTRADAMUS mentors (Sprint 1) |
| Licensing / Access Rights | As agreed at onboarding |
| Data Sensitivity Level | To be confirmed |
| Accessibility | Restricted until onboarding |
| Units | Risk 0-1 or 0-100 (the adapter accepts both) |
| Coordinate Reference System | EPSG:4326 (assumed) |
| Linked Core Modules | M4 |
| MAP Feedback | None yet |
| Validation / Verification | Adapter tested with mock rasters (`tests/test_disease.py`, `tests/test_engine.py`) |

### DD-14 NOSTRADAMUS IoT Observatory in-situ streams (planned)

| Field | Entry |
|---|---|
| Data Source Name | NOSTRADAMUS IoT Observatory collections (demonstration-site stations and the AgroDuet edge node) |
| Description | In-situ weather and soil readings. At Acheleia the call documents list a METER ATMOS 41 station and TEROS 12 soil sensors at 10, 30 and 50 cm. AgroDuet will read station data and write its edge-node readings |
| Version | SDK `nostradamus-ioto-sdk` 0.1.0 (commit 068b4270) |
| Data Source Type | NOSTRADAMUS IoT Observatory |
| Data Format | JSON records through the SDK; AgroDuet record fields: key (device), timestamp (second precision, UTC), coordinates, variable, CF standard name, value, unit, qc, seq, event_id, source |
| Spatial and Temporal Coverage | DLG and Acheleia; from onboarding |
| Update Frequency | Minutes (sensor intervals) |
| Responsible Partner / Data Owner | Site operators and the IoT Observatory operator; AgroDuet for its own edge-node data |
| Contact Point | NOSTRADAMUS helpdesk (IoT Observatory) |
| Licensing / Access Rights | As agreed at onboarding; write, read and master keys |
| Data Sensitivity Level | To be confirmed (device locations on farms) |
| Accessibility | Restricted (API keys) |
| Units | As `EdgeEvent` (Section 3.2) |
| Coordinate Reference System | EPSG:4326 |
| Linked Core Modules | IoT Observatory; M1 and M4 inputs at field scale |
| MAP Feedback | None yet |
| Validation / Verification | Request shapes checked against the official SDK with a mocked server (T5); the live test is skipped without credentials |

### DD-15 AgroDuet demonstration sites and demo fields

| Field | Entry |
|---|---|
| Data Source Name | `SITES` and `FIELDS` in `agroduet/config.py` |
| Description | Two sites (dlg-bernburg, primary; ari-acheleia, secondary) and four demo fields (dlg-ww-01, dlg-ww-02-irr, dlg-wb-01, ach-wb-01) with crop, sowing date, area, irrigation flag, expected yield and field capacity |
| Version | AgroDuet 0.1.0 |
| Data Source Type | Configuration (produced by AgroDuet) |
| Data Format | Python / pydantic objects; GeoJSON via `GET /api/v1/fields` |
| Spatial and Temporal Coverage | Rectangles of 4.0-7.5 ha near the two sites; sowing dates of the 2025/26 season |
| Update Frequency | Manual |
| Responsible Partner / Data Owner | MB Synergius Lab |
| Contact Point | MB Synergius Lab |
| Licensing / Access Rights | Apache-2.0 (as code) |
| Data Sensitivity Level | Public. **The geometries are approximate placeholders, not real plots**; real plot geometries come from DLG / ECoE in Sprint 1 |
| Accessibility | In the repository |
| Units | area_ha: ha; expected_yield_t_ha: t/ha; soil_field_capacity_mm: mm |
| Coordinate Reference System | EPSG:4326 (GeoJSON, longitude-latitude order) |
| Linked Core Modules | All |
| MAP Feedback | None yet |
| Validation / Verification | The NDVI series show a crop rotation inside the dlg-ww-01 polygon (S6), which confirms that it is not a fixed winter-wheat plot |

### DD-16 AgroDuet risk cards

| Field | Entry |
|---|---|
| Data Source Name | AgroDuet `RiskCard` |
| Description | Per field and day: growth stage, drought status, disease risks, prioritised recommendations with economics and explanations, data provenance, validity for offline use |
| Version | Schema 0.1.0 (`agroduet/models.py`) |
| Data Source Type | Derived (produced by AgroDuet) |
| Data Format | JSON (REST API); cached by the PWA |
| Spatial and Temporal Coverage | Any demo field; dates from 1991 (replay; with the limits of the input data) to today (live) |
| Update Frequency | On request; live cards cached 15 min, replay cards 6 h in the API |
| Responsible Partner / Data Owner | MB Synergius Lab |
| Contact Point | MB Synergius Lab |
| Licensing / Access Rights | Outputs of Apache-2.0 software; input attributions apply (see `data_sources` in each card) |
| Data Sensitivity Level | Public for demo fields; for real farms the field identity and decisions are business data of the farm |
| Accessibility | REST API; eight reference cards in `validation/results/cards/` |
| Units | See Section 3.1 |
| Coordinate Reference System | Not applicable (field identifier) |
| Linked Core Modules | M1, M4, Data Cube, IoT Observatory |
| MAP Feedback | None yet |
| Validation / Verification | Schema round trip, no NaN, all text keys translated (eight reference cards, `cards/summary.json`); outputs of uncalibrated heuristics (validation report, Sections 5 and 7) |

### DD-17 AgroDuet edge events

| Field | Entry |
|---|---|
| Data Source Name | AgroDuet `EdgeEvent` |
| Description | One sensor reading of an edge node after unit normalisation and QC; idempotency key `event_id` end to end |
| Version | Schema 0.1.0 |
| Data Source Type | In-situ (edge node); in v0.1 simulated or replayed from ERA5 |
| Data Format | JSON (HTTP, MQTT payloads, IoTO records); SQLite rows in the edge buffer and the API store |
| Spatial and Temporal Coverage | Device location; 15-minute readings in the simulator |
| Update Frequency | Per sensor interval; uploaded in batches after outages |
| Responsible Partner / Data Owner | Operator of the edge node (MB Synergius Lab for the planned DLG node) |
| Contact Point | MB Synergius Lab |
| Licensing / Access Rights | To be agreed with the site owner for real deployments |
| Data Sensitivity Level | Business data of the farm; device coordinates |
| Accessibility | API `POST /api/v1/edge/events`; IoT Observatory once connected |
| Units | See Section 3.2 |
| Coordinate Reference System | EPSG:4326 (`lat`, `lon`) |
| Linked Core Modules | IoT Observatory |
| MAP Feedback | None yet |
| Validation / Verification | T2: 0 lost and 0 stored duplicates in 15 outage-and-crash runs; integration runs in Section 7.3 of the validation report |

### DD-18 AgroDuet edge alerts

| Field | Entry |
|---|---|
| Data Source Name | AgroDuet `EdgeAlert` |
| Description | Alert raised on the edge (or recomputed in the cloud) for infection conditions, critical soil moisture, frost or heat stress; deterministic `alert_id` |
| Version | Schema 0.1.0 |
| Data Source Type | Derived from edge events |
| Data Format | JSON; SQLite |
| Spatial and Temporal Coverage | Per device |
| Update Frequency | Event-driven |
| Responsible Partner / Data Owner | MB Synergius Lab |
| Contact Point | MB Synergius Lab |
| Licensing / Access Rights | As DD-17 |
| Data Sensitivity Level | As DD-17 |
| Accessibility | API `GET/POST /api/v1/edge/alerts` |
| Units | Attributes: `alert_id`, `device_id`, `ts` (UTC), `kind` (infection_conditions, soil_moisture_critical, frost, heat_stress), `target` (disease id or variable), `level` (low, moderate, high), `message_key` (i18n key), `triggered_locally` (bool) |
| Coordinate Reference System | Not applicable |
| Linked Core Modules | IoT Observatory; M4 (infection conditions) |
| MAP Feedback | None yet |
| Validation / Verification | Edge and cloud produced the same 7 alert ids in two integration runs (`edge_cloud_vs_local_alerts*.json`); thresholds partly from cited literature (B2), alert levels heuristic |

### DD-19 Scouting observations

| Field | Entry |
|---|---|
| Data Source Name | AgroDuet `Observation` |
| Description | Field observation entered in the PWA (disease, pest, drought symptom, growth stage or note), possibly offline; idempotency key `client_id` |
| Version | Schema 0.1.0 |
| Data Source Type | User-generated |
| Data Format | JSON; IndexedDB (device), SQLite (API) |
| Spatial and Temporal Coverage | Per field; optional GPS position |
| Update Frequency | Event-driven |
| Responsible Partner / Data Owner | The user (farmer or advisor); stored by the AgroDuet operator |
| Contact Point | MB Synergius Lab |
| Licensing / Access Rights | Owned by the user; to be covered by terms of use before real users are involved (Sprint 2) |
| Data Sensitivity Level | **May contain personal data** (GPS position, free-text note). v0.1 has no server-side retention or deletion policy. Listing (`GET`) requires the bearer token (`AGRODUET_EDGE_TOKEN`); storing (`POST`, the PWA outbox) has no authentication but is bounded (note at most 1,000 characters, coordinate and Zadoks ranges) and rate-limited per client (lab use only) |
| Accessibility | API `POST/GET /api/v1/observations` |
| Units | `severity` 0-5 (ordinal); `zadoks` 0-99; `lat`, `lon` degrees; `observed_at` UTC |
| Coordinate Reference System | EPSG:4326 |
| Linked Core Modules | M4 (planned calibration of disease rules with observations) |
| MAP Feedback | None yet |
| Validation / Verification | Exactly-once storage after an offline period (T4: 1 stored copy, 0.29 s after reconnect) |

### DD-20 Field indicator time series

| Field | Entry |
|---|---|
| Data Source Name | AgroDuet field time series (`GET /api/v1/fields/{id}/timeseries`) |
| Description | Daily series for charts: dates, SPI-3, soil-moisture percentile, Zadoks stage, disease scores per disease |
| Version | AgroDuet 0.1.0 |
| Data Source Type | Derived |
| Data Format | JSON |
| Spatial and Temporal Coverage | Demo fields; requested date range |
| Update Frequency | On request (cached 1 h) |
| Responsible Partner / Data Owner | MB Synergius Lab |
| Contact Point | MB Synergius Lab |
| Licensing / Access Rights | As DD-16 |
| Data Sensitivity Level | As DD-16 |
| Accessibility | REST API |
| Units | SPI dimensionless; percentile 0-100; Zadoks 0-99; scores 0-1 |
| Coordinate Reference System | Not applicable |
| Linked Core Modules | M1, M4 |
| MAP Feedback | None yet |
| Validation / Verification | API series vs season series: max. difference 0.001 in the disease score (S4) |

### DD-21 Validation evidence datasets

| Field | Entry |
|---|---|
| Data Source Name | AgroDuet v0.1 validation results (`validation/results/`) |
| Description | Evidence files of the scientific (S1-S6), technical (T1-T6) and integration checks: JSON and CSV results, PNG charts, screenshots, test logs |
| Version | 2026-11-30 runs |
| Data Source Type | Derived (validation outputs) |
| Data Format | JSON, CSV, PNG, TXT |
| Spatial and Temporal Coverage | DLG 1991-2025, Acheleia 2019/20-2024/25, Sentinel-2 2020-2024 |
| Update Frequency | Re-generated by the validation scripts |
| Responsible Partner / Data Owner | MB Synergius Lab |
| Contact Point | MB Synergius Lab |
| Licensing / Access Rights | Repository licence; third-party derived values keep their attribution (NOTICE); DD-10 consent pending |
| Data Sensitivity Level | Public; the clean-up items P1 (local paths in three test logs) and P2 (yield values in the per-season table and the figure, DD-10) of the validation report were resolved on 2026-11-30, before the first public push |
| Accessibility | In the repository |
| Units | Stated in each file |
| Coordinate Reference System | As the source datasets |
| Linked Core Modules | M1, M4, Data Cube, IoT Observatory |
| MAP Feedback | None yet |
| Validation / Verification | Headline numbers are copied programmatically into `science_summary.json` and `tech_summary.json` |

## 3. Attribute tables

### 3.1 RiskCard

Top level (`agroduet.models.RiskCard`):

| Attribute | Type | Unit / allowed values | Required | Description |
|---|---|---|---|---|
| `field_id` | string | demo field id, e.g. `dlg-ww-01` | yes | Field the card belongs to |
| `date` | date | YYYY-MM-DD, local calendar day | yes | Day of the assessment |
| `generated_at` | datetime | ISO 8601, UTC | yes | Time the card was computed |
| `growth_stage` | GrowthStage | see below | yes | Crop development stage |
| `drought` | DroughtStatus | see below | yes | Drought class and indicators |
| `diseases` | list of DiseaseRisk | see below | yes | One entry per disease of the crop |
| `recommendations` | list of Recommendation | see below | yes | Actions, sorted by priority |
| `overall_level` | enum | `low`, `moderate`, `high` | yes | Combined level for the field list |
| `data_sources` | list of DataSourceRef | see below | yes | Provenance of every input used |
| `offline_valid_until` | datetime | UTC | yes | After this time the PWA shows the card as expired (24 h after a live card, 30 days for replay cards) |
| `mode` | enum | `live`, `replay` | no (default `live`) | `replay` = historical date with observed weather as forecast |
| `version` | string | `0.1.0` | no | Schema version |

`GrowthStage`:

| Attribute | Type | Unit / allowed values | Required | Description |
|---|---|---|---|---|
| `date` | date | YYYY-MM-DD | yes | Day of the stage estimate |
| `zadoks` | integer | 0-99 (Zadoks decimal code, BBCH-compatible for cereals) | yes | Growth stage |
| `label_key` | string | i18n key, e.g. `gs.stem_elongation` | yes | Name of the stage for display |
| `gdd_since_sowing` | number | degC days | yes | Thermal time accumulated since sowing |
| `source` | enum | `agroduet-gdd` (default) and the other source kinds | no | Producer of the estimate |

`DroughtStatus`:

| Attribute | Type | Unit / allowed values | Required | Description |
|---|---|---|---|---|
| `date` | date | YYYY-MM-DD | yes | Day of the assessment |
| `cdi_class` | enum | `normal`, `watch`, `warning`, `alert`, `partial_recovery`, `recovery` | yes | Combined Drought Indicator class (EDO scheme) |
| `spi_1` | number or null | dimensionless (standard normal scale) | no | 30-day Standardized Precipitation Index |
| `spi_3` | number or null | dimensionless | no | 90-day Standardized Precipitation Index |
| `soil_moisture_percentile` | number or null | 0-100 | no | Root-zone soil moisture vs the 1991-2020 climatology of the same day of year |
| `ndvi_anomaly_z` | number or null | z-score | no | Sentinel-2 NDVI anomaly (when a recent valid scene exists) |
| `water_deficit_mm` | number or null | mm | no | Root-zone depletion of the FAO-56 bucket model |
| `outlook_7d` | enum | `improving`, `stable`, `worsening` | no (default `stable`) | Expected change over the next 7 days |
| `drivers` | list of Driver | see below | no | Explanatory factors |
| `source` | enum | `agroduet-indicators` (default) or `nostradamus-m1` | no | Producer of the class |

`DiseaseRisk`:

| Attribute | Type | Unit / allowed values | Required | Description |
|---|---|---|---|---|
| `disease` | enum | `septoria_tritici`, `yellow_rust`, `brown_rust`, `powdery_mildew`, `fusarium_head_blight`, `net_blotch` | yes | Disease |
| `date` | date | YYYY-MM-DD | yes | Day of the score |
| `score` | number | 0-1 | yes | Current risk |
| `level` | enum | `low`, `moderate`, `high` (thresholds 0.35 and 0.65, heuristic) | yes | Risk class |
| `infection_events_14d` | integer | count | no (default 0) | Model infection events in the past 14 days |
| `forecast_scores` | list of numbers | 0-1 each, typically 3 days | no | Risk for the next days |
| `drivers` | list of Driver | see below | no | Explanatory factors |
| `source` | enum | `agroduet-rules` (default) or `nostradamus-m4` | no | Producer of the score |

`Recommendation`:

| Attribute | Type | Unit / allowed values | Required | Description |
|---|---|---|---|---|
| `id` | string | unique within the card | yes | Identifier |
| `kind` | enum | `fungicide`, `no_fungicide`, `irrigation`, `nitrogen_timing`, `scouting`, `no_action` | yes | Type of action |
| `priority` | integer | 1 = act now, 2 = plan, 3 = information | yes | Ordering on the card |
| `window_start`, `window_end` | date or null | YYYY-MM-DD | no | Time window of the action |
| `target` | string or null | disease id, `root_zone`, `drought`, ... | no | What the action addresses |
| `amount` | number or null | mm for irrigation | no | Quantity |
| `economic` | EconomicAssessment or null | see below | no | Economic check (fungicide items) |
| `confidence` | number | 0-1 (heuristic, not a calibrated probability) | yes | Data completeness x agreement of sources; the PWA labels it "Data completeness ... % (heuristic)" |
| `explanation` | Explanation | see below | yes | Text, drivers, sources, limitations |

`EconomicAssessment`:

| Attribute | Type | Unit | Required | Description |
|---|---|---|---|---|
| `yield_potential_t_ha` | number | t/ha | yes | Attainable yield after the drought adjustment |
| `expected_loss_t_ha` | number | t/ha | yes | Expected yield loss without treatment |
| `avoidable_loss_eur_ha` | number | EUR/ha | yes | Expected loss x efficacy x price |
| `treatment_cost_eur_ha` | number | EUR/ha | yes | Product plus application |
| `net_benefit_eur_ha` | number | EUR/ha | yes | Avoidable loss minus treatment cost |
| `price_eur_t` | number | EUR/t | yes | Grain price used |
| `decision` | enum | `treat` (net > +10), `do_not_treat` (net < -10), `borderline` | yes | Result of the economic threshold |

`Explanation`, `Driver` and `DataSourceRef`:

| Object.attribute | Type | Unit / allowed values | Required | Description |
|---|---|---|---|---|
| `Explanation.summary_key` | string | i18n template key | yes | Text template |
| `Explanation.params` | object | template parameters | no | Values inserted into the template |
| `Explanation.text` | string or null | requested language (en, de, lt, el) | no | Rendered text (filled by the API) |
| `Explanation.drivers` | list of Driver | - | no | Factors behind the recommendation |
| `Explanation.data_sources` | list of strings | `DataSourceRef.id` values | no | Sources used |
| `Explanation.limitations` | list of strings | i18n keys, e.g. `limit.rules_baseline` | no | Caveats shown in the "Why?" drawer |
| `Driver.key` | string | i18n key, e.g. `driver.leaf_wetness_hours` | yes | Factor name |
| `Driver.value` | number | see `unit` | yes | Factor value |
| `Driver.unit` | string | e.g. `h`, `mm`, `degC`, `EUR/ha` | no | Unit of the value |
| `Driver.weight` | number | signed contribution to the score (sum about the score), 0 if not applicable | no | Effect on the score |
| `Driver.source` | enum | `agroduet-rules`, `agroduet-gdd`, `agroduet-indicators`, `nostradamus-m1`, `nostradamus-m4`, `nostradamus-datacube`, `nostradamus-ioto`, `external` | no | Producer |
| `DataSourceRef.id` | string | e.g. `open-meteo-era5`, `nostradamus-germany-dc-s2_l2a` | yes | Identifier |
| `DataSourceRef.name`, `.provider` | string | - | yes | Display name and provider |
| `DataSourceRef.url`, `.license` | string or null | - | no | Link and licence |
| `DataSourceRef.retrieved_at` | datetime or null | UTC | no | Retrieval time |
| `DataSourceRef.freshness_hours` | number or null | h | no | Age of the newest observation used |
| `DataSourceRef.nostradamus_component` | string or null | `Data Cube`, `IoT Observatory`, `M1`, `M4` | no | NOSTRADAMUS component, if any |

### 3.2 EdgeEvent

(`agroduet.models.EdgeEvent`; canonical units and plausible ranges from `agroduet/edge/rules.py`, `VARIABLE_SPECS`.)

| Attribute | Type | Unit / allowed values | Required | Description |
|---|---|---|---|---|
| `event_id` | string | UUID; 1-128 characters | yes | Idempotency key from the edge node to the API and the IoT Observatory |
| `device_id` | string | e.g. `dlg-edge-01`; 1-128 characters | yes | Sensor node |
| `seq` | integer | 0 to 2^63-1; increases by 1 per device (= ingest order on the node) | yes | Sequence number for gap detection; the cloud re-evaluates alerts in this order |
| `ts` | datetime | UTC; years 1900-2100 | yes | Measurement time |
| `variable` | enum | see the next table | yes | Measured variable |
| `value` | number | canonical unit of the variable; finite (no NaN / infinity) | yes | Measured value after conversion |
| `unit` | string | canonical unit (UDUNITS style); at most 32 characters | yes | Unit of `value`; the original unit is kept when no conversion is known |
| `lat`, `lon` | number or null | degrees, EPSG:4326; -90..90 / -180..180 | no | Device position |
| `qc` | enum | `ok`, `suspect` (unit not recognised), `bad` (outside the plausible range) | no (default `ok`) | Quality flag set at ingest |

| `variable` | Canonical unit | Plausible range (heuristic) | Meaning |
|---|---|---|---|
| `air_temperature` | degC | -45 to 50 | Air temperature at screen height |
| `relative_humidity` | % | 0 to 100 | Relative humidity |
| `precipitation` | mm | 0 to 100 | Precipitation sum over the reading interval |
| `leaf_wetness` | 1 | 0 to 1 | Fraction of the interval the leaf sensor was wet |
| `soil_moisture_10cm`, `soil_moisture_30cm`, `soil_moisture_50cm` | m3 m-3 | 0 to 0.65 | Volumetric soil water content |
| `soil_temperature_10cm` | degC | -30 to 50 | Soil temperature at 10 cm |
| `wind_speed` | m s-1 | 0 to 75 | Wind speed |
| `solar_radiation` | W m-2 | 0 to 1500 | Global shortwave irradiance |
| `air_pressure` | hPa | 500 to 1100 | Station air pressure |

Known unit conversions at ingest: K to degC; % to m3 m-3 (soil moisture) and % to fraction (leaf
wetness); kPa and Pa to hPa; km/h to m/s.
