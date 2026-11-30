<!-- SPDX-License-Identifier: Apache-2.0 -->
# AgroDuet v0.1 – internal module contract

This file is the single source of truth for how the parts of the lab prototype fit together.
Shared models live in `agroduet/models.py` (pydantic v2) and sites/fields/endpoints in
`agroduet/config.py`. **Do not edit those two files** (except the integrator); code against them.

## 0. Conventions
* Python 3.14, venv at `prototype/.venv` (`.venv/Scripts/python.exe` on Windows; run from `prototype/`).
* Installed: numpy, scipy, pandas, xarray, rasterio (GDAL 3.12), odc-stac, pystac-client,
  planetary-computer, pyproj, shapely, fastapi, uvicorn, httpx, requests, pydantic v2, pytest,
  paho-mqtt, nostradamus-ioto-sdk (official NOSTRADAMUS IoTO SDK, MIT). Add other deps only if needed
  and list them in `requirements.txt` (append a line; do not rewrite the file).
* Daily weather DataFrame (`pd.DataFrame`, index = `DatetimeIndex` named `date`, local calendar days,
  tz-naive) columns: `tmin, tmax, tmean` (°C), `precip` (mm), `rh_mean` (%), `et0` (mm, FAO-56),
  `sm_0_7`, `sm_7_28`, `sm_28_100` (volumetric m³/m³), `leaf_wet_hours` (h, derived), `wind_mean` (m/s).
* Hourly weather DataFrame: index = tz-naive local `DatetimeIndex` named `time`; columns
  `temp` (°C), `rh` (%), `precip` (mm), `dewpoint` (°C), `wind` (m/s), `leaf_wet` (0/1 derived:
  rh ≥ 90 % or precip ≥ 0.1 mm), `sm_0_7` (m³/m³, optional).
* Every network function must work offline from the on-disk cache (`config.CACHE_DIR`) and tests must
  not need the network unless marked `@pytest.mark.network` (fixtures in `tests/fixtures/`).
* Never invent validation numbers. Anything that is a heuristic or an assumption is labelled as such
  in docstrings and in `Explanation.limitations`.
* No secrets in code. Endpoints from `config`.

## 1. Module ownership (parallel build – touch only your files)
| Owner | Files |
|---|---|
| B1 weather+drought | `agroduet/data/__init__.py`, `agroduet/data/weather.py`, `agroduet/drought/*`, `tests/test_weather.py`, `tests/test_drought.py`, `tests/fixtures/weather_*` |
| B2 disease+phenology | `agroduet/disease/*`, `tests/test_disease.py`, `tests/test_phenology.py`, `tests/fixtures/disease_*` |
| B3 EO / Data Cube | `agroduet/data/stac_eo.py`, `agroduet/data/eo_backends.py`, `tests/test_stac_eo.py`, `tests/fixtures/eo_*` |
| B4 edge + IoTO | `agroduet/edge/*`, `agroduet/data/ioto.py`, `tests/test_edge.py`, `tests/test_ioto.py` |
| B5 engine + API | `agroduet/engine/*`, `agroduet/api/*`, `agroduet/i18n/*`, `tests/test_engine.py`, `tests/test_api.py` |
| B6 PWA | `pwa/**` |

## 2. Function signatures

### B1 – `agroduet.data.weather`
```python
def get_daily(lat: float, lon: float, start: date, end: date) -> pd.DataFrame
def get_hourly(lat: float, lon: float, start: date, end: date) -> pd.DataFrame
def get_forecast_daily(lat: float, lon: float, days: int = 7) -> pd.DataFrame
def get_forecast_hourly(lat: float, lon: float, days: int = 3) -> pd.DataFrame
def weather_source_ref() -> DataSourceRef   # provenance (ERA5 / ERA5-Land via Open-Meteo, CC BY 4.0)
```
Source: Open-Meteo archive (ERA5/ERA5-Land reanalysis) and forecast APIs, cached as CSV/parquet per
(lat, lon, year). In the programme these are replaced by IoTO in-situ series + Data Cube layers
(same DataFrame contract).

### B1 – `agroduet.drought`
```python
# spi.py
def spi(precip_daily: pd.Series, scale_days: int, calib_start: str = "1991-01-01",
        calib_end: str = "2020-12-31") -> pd.Series          # gamma-fitted SPI, daily resolution
# indicators.py
def soil_moisture_percentile(sm: pd.Series, clim_years: tuple[int, int] = (1991, 2020)) -> pd.Series
def ndvi_anomaly_z(ndvi: pd.Series, clim: pd.DataFrame | None) -> pd.Series
def water_balance(daily: pd.DataFrame, field_capacity_mm: float, crop: str, sowing: date) -> pd.DataFrame
        # bucket model: columns depletion_mm, taw_mm, raw_mm, ks
def classify_cdi(spi_3: float | None, spi_1: float | None, sm_pct: float | None,
                 ndvi_z: float | None, prev_class: str | None = None) -> str   # DroughtClass
def drought_status(field: FieldParcel, on: date, daily_hist: pd.DataFrame,
                   forecast_daily: pd.DataFrame | None = None,
                   ndvi: pd.Series | None = None, m1_cdi_class: str | None = None) -> DroughtStatus
```
`daily_hist` must contain ≥ 30 years (1991-2020 climatology) for SPI/percentiles; functions degrade
gracefully (None values + limitation key) when history is shorter.

### B2 – `agroduet.disease`
```python
# phenology.py
def season_sowing_date(field: FieldParcel, on: date) -> date   # same month/day, latest before `on`
def growth_stage(crop: str, sowing: date, daily: pd.DataFrame, on: date) -> GrowthStage
def growth_stage_series(crop: str, sowing: date, daily: pd.DataFrame) -> pd.Series  # zadoks per day
# rules.py   (transparent, literature-based infection-condition heuristics; NOT the M4 model)
DISEASES_BY_CROP: dict[str, list[str]]
def hourly_infection_conditions(hourly: pd.DataFrame) -> pd.DataFrame  # per-disease 0/1 per hour
def daily_risk_series(crop: str, hourly: pd.DataFrame, daily: pd.DataFrame,
                      zadoks: pd.Series) -> dict[str, pd.DataFrame]
        # per disease: columns score (0..1), level, infection_event (bool), drivers (json str)
def disease_risks(field: FieldParcel, on: date, hourly_hist: pd.DataFrame, daily_hist: pd.DataFrame,
                  hourly_fc: pd.DataFrame | None = None) -> list[DiseaseRisk]
# m4_adapter.py   (consumes NOSTRADAMUS M4 output rasters: daily 10 m GeoTIFF, EPSG:4326)
def field_risk_from_m4(raster_path_or_url: str, geometry: dict, disease: str) -> float | None
def write_mock_m4_raster(path: str, bbox: tuple[float, float, float, float], value: float) -> str
```

### B3 – `agroduet.data.stac_eo` / `eo_backends`
```python
class NostradamusStac:   # discovery against NOSTRADAMUS Data Cube Explorer STAC (STAC 1.1.0)
    def __init__(self, base_url: str = config.NOSTRADAMUS_DC_STAC["germany"]) -> None
    def collections(self) -> list[dict]
    def search(self, collection: str, bbox, start: date, end: date, limit: int = 100) -> list[dict]
        # uses /collections/{id}/items?bbox=&datetime= (the cross-collection /search returns 500)
class EOBackend(Protocol):
    def ndvi_timeseries(self, geometry: dict, start: date, end: date, max_cloud: float = 60) -> pd.DataFrame
        # columns: ndvi_mean, ndvi_p10, ndvi_p90, valid_fraction ; index: date
class StacEOBackend:      # NOSTRADAMUS STAC discovery + Planetary Computer signed COG range reads, SCL mask
class DatacubeEOBackend:  # same API via datacube.Datacube().load(product="s2_l2a", ...) inside CiaB
def export_cog(arr: xr.DataArray, path: str) -> str
def eo_source_ref(site_country: str) -> DataSourceRef
```

### B4 – `agroduet.edge` / `agroduet.data.ioto`
```python
class RingBuffer:   # SQLite (WAL), persistent, capacity N, oldest-drop with counter, at-least-once
    def __init__(self, path: str, capacity: int = 100_000)
    def append(self, ev: EdgeEvent) -> None
    def peek_batch(self, n: int = 500) -> list[EdgeEvent]
    def ack(self, event_ids: list[str]) -> int
    def __len__(self) -> int
    dropped: int
class Transport(Protocol):
    def send(self, events: list[EdgeEvent]) -> list[str]      # returns acknowledged event_ids
class HttpTransport / MqttTransport / IoTOTransport / FlakyTransport (test double: scheduled outages)
class EdgeNode:
    def __init__(self, device_id: str, buffer: RingBuffer, transport: Transport, lat=None, lon=None)
    def ingest(self, variable: str, value: float, unit: str, ts: datetime) -> list[EdgeAlert]
        # local rules: leaf-wetness+temperature infection conditions, soil-moisture critical, frost
    def sync(self, max_batches: int = 100) -> dict            # {"sent": n, "pending": m, "online": bool}
# agroduet/data/ioto.py
class IoTOAdapter:   # wraps nostradamus_ioto_sdk.NostradamusClient (Write key for ingest, Read key for queries)
    def to_payload(self, ev: EdgeEvent) -> dict
    def push_events(self, collection_id: str, events: list[EdgeEvent]) -> int
    def query_series(self, collection_id: str, variable: str, start: datetime, end: datetime) -> pd.DataFrame
```

### B5 – `agroduet.engine` and `agroduet.api`
```python
# engine/fusion.py
def yield_potential(field: FieldParcel, drought: DroughtStatus, gs: GrowthStage) -> float
def economic_assessment(field, disease: DiseaseRisk, gs: GrowthStage, yield_pot: float,
                        price_eur_t: float | None = None) -> EconomicAssessment
def build_risk_card(field: FieldParcel, on: date, *, lang: str = "en",
                    daily_hist=None, hourly_hist=None, daily_fc=None, hourly_fc=None,
                    ndvi=None, m1_cdi_class=None, m4_scores: dict[str, float] | None = None) -> RiskCard
        # loads missing data itself via B1/B3; replay mode when `on` < today
        # implemented extras (keyword-only): price_eur_t, treatment_cost_eur_ha, efficacy, today_override
# engine/explain.py
def render(summary_key: str, params: dict, lang: str) -> str      # EN, DE, LT, EL templates
```
The cross-domain logic (core novelty): drought status → attainable yield → economic threshold for
each fungicide decision (treat only if avoidable loss × price > cost); drought also gates nitrogen
top-dressing timing and irrigation scheduling (irrigated plots); disease rules are overridden by M4
scores when available (source = "nostradamus-m4"; the rule drivers are then kept with weight 0);
confidence reflects data completeness/agreement (heuristic, shown as "data completeness" in the PWA).

### REST API (FastAPI, OpenAPI v3 at `/docs` and `/openapi.json`)
| Method | Path | Returns |
|---|---|---|
| GET | `/api/v1/health` | `{"status":"ok","version":"0.1.0"}` |
| GET | `/api/v1/sites` | `list[Site]` |
| GET | `/api/v1/fields` | GeoJSON `FeatureCollection` (properties = FieldParcel minus geometry) |
| GET | `/api/v1/fields/{field_id}/riskcard?date=YYYY-MM-DD&lang=en` | `RiskCard` (texts rendered); `date` defaults to the field site's local date (fixed standard time of the weather contract); optional `price_eur_t`, `treatment_cost_eur_ha`, `efficacy` override the economic defaults |
| GET | `/api/v1/fields/{field_id}/timeseries?start=&end=` | `{"dates":[...],"spi_3":[...],"soil_moisture_percentile":[...],"zadoks":[...],"disease":{"septoria_tritici":[...],...}}` |
| POST | `/api/v1/edge/events` | body `list[EdgeEvent]` → `{"accepted":n,"duplicates":m}` (idempotent; bearer token, see `AGRODUET_EDGE_TOKEN`) |
| POST | `/api/v1/edge/alerts` | body `list[EdgeAlert]` (alerts raised locally on an edge node) → `{"accepted":n,"duplicates":m}` (idempotent on alert_id) |
| GET | `/api/v1/edge/alerts?device_id=&since=&limit=` | `list[EdgeAlert]`, newest first (edge uploads + cloud re-evaluation of uploaded events) |
| POST | `/api/v1/observations` | body `Observation` → `{"stored":true,"duplicate":false}` (idempotent on client_id) |
| GET | `/api/v1/observations?field_id=&limit=` | `list[Observation]`, newest first (bearer token) |
| GET | `/api/v1/datasources` | `list[DataSourceRef]` |
| GET | `/api/v1/eo/scenes?field_id=&start=&end=` | list of STAC item summaries from NOSTRADAMUS Data Cube |
| GET | `/api/v1/i18n/{lang}` | `{"lang","supported","messages"}` - the engine's label catalogue (EN merged in); the PWA uses it as a fallback layer |
| GET | `/` | the PWA (static files from `pwa/`) |

### Integration notes (integrator, 2026-11-30)
* **Reference period.** B1 fits SPI and soil-moisture percentiles on 1991-2020 but uses only observations
  up to `on` for the values. For replays before 2021 the engine therefore hands B1 the daily data up to
  2020-12-31 (`fusion.reference_frame`); growth stage, disease rules and the irrigation/nitrogen rules
  still see data up to `on` only. Such cards carry `limit.replay_reference_period`.
* **NDVI (B3).** `fusion.load_ndvi`: B3 `StacEOBackend` for whole years since 2020-01-01 in cache-only
  mode (no network), live COG reads only with `AGRODUET_RISKCARD_EO=1`; fallback to the committed fixture
  `tests/fixtures/eo_ndvi_<field>.csv`; scenes after `on` are dropped. NDVI is used (and cited as a data
  source) only if a valid scene lies within the CDI look-back of B1 (360 + 16 days).
* **Edge alerts in the cloud.** `POST /edge/events` feeds the stored events of each device above its evaluation
  watermark (in `seq` = edge ingest order) into a cloud copy of B4's stateful `RuleEngine` whose state is
  persisted in SQLite (`edge_rule_state`, with the watermark, committed together with the alerts), so alert
  episodes continue across upload batches, a failed evaluation is repeated on the next upload, and the
  deterministic alert ids equal the edge node's local ones (also for readings that arrived late).
  Crop filter: `AGRODUET_EDGE_DEVICE_CROPS` (`device=crop,...`), else the crop of the nearest demo field to
  the device coordinates (heuristic), else all crops.
* **Overall level.** The drought class raises `RiskCard.overall_level` fully only while drought advice is
  meaningful (Zadoks 21-86 and 7-day mean temperature >= 5 degC); otherwise by one level less (heuristic).
* **Growth stage outside the calibration region.** Cards of fields outside the DLG region carry
  `limit.phenology_not_validated_site` (B2 calibrated on DWD stations within 50 km of Bernburg).
* **No crop between harvest and sowing** (fix of D3, 2026-11-30). Once the season's crop has been ripe
  (Zadoks 92) for more than 14 days (`fusion.POST_RIPE_DAYS`, heuristic) and until the field's next sowing
  date, `RiskCard.growth_stage` is `{"zadoks": 0, "label_key": "gs.no_crop", "gdd_since_sowing": 0}` and the
  only recommendation is `no_action` with `rec.no_crop` (next sowing date in `params.sowing`); the time series
  has `zadoks: null` on the same days.
* **Error bodies** (fix of D2, 2026-11-30). Every HTTP 422 has FastAPI's validation-error body
  `{"detail": [{"loc": [...], "msg": "...", "type": "..."}]}`, also for checks made inside an endpoint (e.g. a
  future `date`); 400, 401, 403, 404, 413, 429 and 503 answer `{"detail": "<text>"}`, except the 503 of
  `/eo/scenes` (`{"detail": {"error": "...", "message": "..."}}`). All are declared in `/openapi.json`.

### B6 – PWA (`pwa/`)
Vanilla ES modules, no build step, no CDN at runtime (vendor files copied into `pwa/vendor/`),
service worker (`sw.js`) with app-shell precache + stale-while-revalidate for `/api/v1/*` GET +
IndexedDB outbox for POSTs (observations) replayed on reconnect. i18n JSON: en, de, lt, el.
Screens: field list → field risk card (growth stage, drought class, disease bars, recommendations
with "Why?" drawer showing drivers + data sources + limitations), offline/stale banner,
scouting form, settings (language, price, costs, large-text mode, high-contrast mode).
Accessibility: WCAG 2.1 AA colours, 44 px touch targets, works on 360 px wide screens, icons + text
(never colour alone).
