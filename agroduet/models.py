# SPDX-License-Identifier: Apache-2.0
"""Shared data models for AgroDuet (contract between all modules, the REST API and the PWA).

Do not change field names without updating docs/CONTRACT.md, the API and the PWA.
All timestamps are timezone-aware UTC unless stated otherwise; dates are local calendar dates.
"""
from __future__ import annotations

from datetime import date, datetime
from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field as PField, field_validator

# Bounds of the API input models (edge events / alerts, scouting observations). Fix 2026-11-30 after a
# security review: unbounded ids, coordinates and timestamps caused HTTP 500s and silent data loss.
ID_MAX_LENGTH = 128
NOTE_MAX_LENGTH = 1000          # same limit as the PWA scouting form (pwa/src/views/scout.js NOTE_MAX)
SEQ_MAX = 2**63 - 1             # SQLite INTEGER range
TS_MIN_YEAR, TS_MAX_YEAR = 1900, 2100


def _sane_timestamp(value: datetime) -> datetime:
    """Reject timestamps outside 1900-2100 (also keeps the UTC conversion of the store in range)."""
    if not TS_MIN_YEAR <= value.year <= TS_MAX_YEAR:
        raise ValueError(f"timestamp must be between {TS_MIN_YEAR} and {TS_MAX_YEAR}")
    return value


CropId = Literal["winter_wheat", "winter_barley", "spring_barley", "grain_maize"]
DiseaseId = Literal[
    "septoria_tritici",      # Zymoseptoria tritici leaf blotch (wheat)
    "yellow_rust",           # Puccinia striiformis (wheat, barley)
    "brown_rust",            # Puccinia triticina (wheat) / P. hordei (barley)
    "powdery_mildew",        # Blumeria graminis (wheat, barley)
    "fusarium_head_blight",  # Fusarium spp. at anthesis (wheat)
    "net_blotch",            # Pyrenophora teres (barley)
]
RiskLevel = Literal["low", "moderate", "high"]
# EDO Combined Drought Indicator classes (+ "normal")
DroughtClass = Literal["normal", "watch", "warning", "alert", "partial_recovery", "recovery"]
SourceKind = Literal[
    "agroduet-rules",       # AgroDuet transparent baseline rules (lab prototype)
    "agroduet-gdd",         # AgroDuet thermal-time phenology
    "agroduet-indicators",  # AgroDuet drought indicators (SPI, soil-moisture, NDVI anomaly)
    "nostradamus-m1",       # NOSTRADAMUS Module 1 drought early warning output (CDI GeoTIFF)
    "nostradamus-m4",       # NOSTRADAMUS Module 4 pest/disease risk output (daily 10 m GeoTIFF)
    "nostradamus-datacube", # NOSTRADAMUS Data Cube / STAC (EO)
    "nostradamus-ioto",     # NOSTRADAMUS IoT Observatory
    "external",             # external open data (e.g. Open-Meteo / ERA5)
]


class DataSourceRef(BaseModel):
    """Provenance record shown to the user (transparency / Trustworthy AI)."""
    id: str                                   # e.g. "open-meteo-era5", "nostradamus-germany-dc-s2_l2a"
    name: str
    provider: str
    url: Optional[str] = None
    license: Optional[str] = None
    retrieved_at: Optional[datetime] = None
    freshness_hours: Optional[float] = None   # age of newest observation used
    nostradamus_component: Optional[str] = None  # "Data Cube", "IoT Observatory", "M1", "M4", None


class Site(BaseModel):
    id: str
    name: str
    country: str
    lat: float
    lon: float
    elevation_m: Optional[float] = None
    timezone: str = "Europe/Berlin"
    role: Literal["primary", "secondary"] = "primary"
    notes: Optional[str] = None


class FieldParcel(BaseModel):
    id: str
    name: str
    site_id: str
    crop: CropId
    sowing_date: date
    geometry: dict[str, Any]                  # GeoJSON Polygon in EPSG:4326
    area_ha: float
    irrigated: bool = False
    expected_yield_t_ha: float                # farmer's / site's attainable yield in a normal season
    soil_field_capacity_mm: Optional[float] = None  # plant-available water in root zone at field capacity


class Driver(BaseModel):
    """One explanatory factor behind a score (explainability)."""
    key: str                                  # i18n key, e.g. "driver.leaf_wetness_hours"
    value: float
    unit: str = ""
    weight: float = 0.0                       # signed contribution to the score (sum ~ score) or 0 if n/a
    source: SourceKind = "agroduet-rules"


class GrowthStage(BaseModel):
    date: date
    zadoks: int                               # 0..99 decimal code (BBCH-compatible for cereals)
    label_key: str                            # i18n key, e.g. "gs.stem_elongation"
    gdd_since_sowing: float
    source: SourceKind = "agroduet-gdd"


class DroughtStatus(BaseModel):
    date: date
    cdi_class: DroughtClass
    spi_1: Optional[float] = None             # 30-day SPI
    spi_3: Optional[float] = None             # 90-day SPI
    soil_moisture_percentile: Optional[float] = None  # 0..100 vs. climatology for that day-of-year
    ndvi_anomaly_z: Optional[float] = None    # z-score vs. climatology (if EO available)
    water_deficit_mm: Optional[float] = None  # root-zone depletion estimate (bucket model)
    outlook_7d: Literal["improving", "stable", "worsening"] = "stable"
    drivers: list[Driver] = []
    source: SourceKind = "agroduet-indicators"


class DiseaseRisk(BaseModel):
    disease: DiseaseId
    date: date
    score: float = PField(ge=0.0, le=1.0)     # 0..1 current risk
    level: RiskLevel
    infection_events_14d: int = 0             # number of model infection events in the past 14 days
    forecast_scores: list[float] = []         # next days (typically 3), 0..1
    drivers: list[Driver] = []
    source: SourceKind = "agroduet-rules"


class EconomicAssessment(BaseModel):
    yield_potential_t_ha: float               # attainable yield after drought adjustment
    expected_loss_t_ha: float                 # yield loss expected without treatment
    avoidable_loss_eur_ha: float              # expected_loss * efficacy * price
    treatment_cost_eur_ha: float              # product + application
    net_benefit_eur_ha: float                 # avoidable_loss - treatment_cost
    price_eur_t: float
    decision: Literal["treat", "do_not_treat", "borderline"]


class Explanation(BaseModel):
    summary_key: str                          # i18n template key
    params: dict[str, Any] = {}               # template parameters
    text: Optional[str] = None                # rendered text in requested language (filled by API)
    drivers: list[Driver] = []
    data_sources: list[str] = []              # DataSourceRef ids
    limitations: list[str] = []               # i18n keys for caveats


class Recommendation(BaseModel):
    id: str
    kind: Literal["fungicide", "no_fungicide", "irrigation", "nitrogen_timing", "scouting", "no_action"]
    priority: int = PField(ge=1, le=3)        # 1 = act now, 2 = plan, 3 = info
    window_start: Optional[date] = None
    window_end: Optional[date] = None
    target: Optional[str] = None              # e.g. disease id or "root_zone"
    amount: Optional[float] = None            # e.g. irrigation mm
    economic: Optional[EconomicAssessment] = None
    confidence: float = PField(ge=0.0, le=1.0)   # heuristic data completeness x agreement, NOT a probability
    explanation: Explanation


class RiskCard(BaseModel):
    """Everything the PWA needs for one field and one day; cached offline by the PWA."""
    field_id: str
    date: date
    generated_at: datetime
    growth_stage: GrowthStage
    drought: DroughtStatus
    diseases: list[DiseaseRisk]
    recommendations: list[Recommendation]
    overall_level: RiskLevel
    data_sources: list[DataSourceRef]
    offline_valid_until: datetime             # PWA shows "stale" banner after this
    mode: Literal["live", "replay"] = "live"   # replay = historical date (lab validation / demos)
    version: str = "0.1.0"


EdgeVariable = Literal[
    "air_temperature", "relative_humidity", "precipitation", "leaf_wetness",
    "soil_moisture_10cm", "soil_moisture_30cm", "soil_moisture_50cm",
    "soil_temperature_10cm", "wind_speed", "solar_radiation", "air_pressure",
]


class EdgeEvent(BaseModel):
    """One in-situ reading (IoTO-compatible: timestamp, coordinates, standardized variable, unit)."""
    event_id: str = PField(min_length=1, max_length=ID_MAX_LENGTH)   # UUID, idempotency key end-to-end
    device_id: str = PField(min_length=1, max_length=ID_MAX_LENGTH)
    seq: int = PField(ge=0, le=SEQ_MAX)       # monotonically increasing per device
    ts: datetime                              # UTC (1900-2100)
    variable: EdgeVariable
    value: float = PField(allow_inf_nan=False)
    unit: str = PField(max_length=32)
    lat: Optional[float] = PField(default=None, ge=-90.0, le=90.0)
    lon: Optional[float] = PField(default=None, ge=-180.0, le=180.0)
    qc: Literal["ok", "suspect", "bad"] = "ok"

    _check_ts = field_validator("ts")(_sane_timestamp)


class EdgeAlert(BaseModel):
    alert_id: str = PField(min_length=1, max_length=ID_MAX_LENGTH)
    device_id: str = PField(min_length=1, max_length=ID_MAX_LENGTH)
    ts: datetime                              # UTC (1900-2100)
    kind: Literal["infection_conditions", "soil_moisture_critical", "frost", "heat_stress"]
    target: Optional[str] = PField(default=None, max_length=64)   # disease id for infection_conditions
    level: RiskLevel
    message_key: str = PField(max_length=ID_MAX_LENGTH)
    triggered_locally: bool = True            # computed on the edge without cloud round-trip

    _check_ts = field_validator("ts")(_sane_timestamp)


class Observation(BaseModel):
    """Farmer/advisor scouting observation captured in the PWA (possibly offline)."""
    client_id: str = PField(min_length=1, max_length=ID_MAX_LENGTH)   # UUID generated on the device
    field_id: str = PField(min_length=1, max_length=ID_MAX_LENGTH)
    observed_at: datetime                     # 1900-2100
    kind: Literal["disease", "pest", "drought_symptom", "growth_stage", "note"]
    disease: Optional[DiseaseId] = None
    severity: Optional[int] = PField(default=None, ge=0, le=5)
    zadoks: Optional[int] = PField(default=None, ge=0, le=99)
    note: Optional[str] = PField(default=None, max_length=NOTE_MAX_LENGTH)
    lat: Optional[float] = PField(default=None, ge=-90.0, le=90.0)
    lon: Optional[float] = PField(default=None, ge=-180.0, le=180.0)

    _check_ts = field_validator("observed_at")(_sane_timestamp)
