# SPDX-License-Identifier: Apache-2.0
"""Build the PWA mock data (pwa/mock/*.json) strictly from the shared contract.

Every risk card is constructed as an ``agroduet.models.RiskCard`` (pydantic v2), so the files are
valid against the contract by construction; fields and sites come from ``agroduet.config``.

IMPORTANT - HONESTY NOTE: the numbers in the mock risk cards are ILLUSTRATIVE, hand-chosen values
for interface development and demos (``?mock=1``). They are NOT outputs of the AgroDuet engine,
NOT observations and NOT validation results. Each card carries the limitation key
``limitation.mock_data`` and the PWA shows a "mock data" banner. They were chosen to be internally
consistent (e.g. disease-driver weights sum to the score; avoidable loss = expected loss x 0.70
efficacy x price; decisions follow the engine's +-10 EUR/ha band, as in src/economics.js) and to exercise
every UI state: drought alert, high Septoria risk, irrigation advice, borderline economics.

Usage (from prototype/):
    .venv/Scripts/python.exe pwa/tools/build_mock.py           # (re)write pwa/mock/
    .venv/Scripts/python.exe pwa/tools/build_mock.py --check   # exit 1 if files differ
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

PWA_DIR = Path(__file__).resolve().parent.parent
ROOT_DIR = PWA_DIR.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from agroduet import config  # noqa: E402
from agroduet.models import (  # noqa: E402
    DataSourceRef, DiseaseRisk, Driver, DroughtStatus, EconomicAssessment, Explanation,
    GrowthStage, Recommendation, RiskCard,
)

MOCK_DIR = PWA_DIR / "mock"
EN = json.loads((PWA_DIR / "i18n" / "en.json").read_text(encoding="utf-8"))

GENERATED_AT = datetime(2026, 11, 30, 8, 0, tzinfo=timezone.utc)
VALID_UNTIL = GENERATED_AT + timedelta(days=30)               # = engine REPLAY_CARD_VALIDITY (replay cards)
RETRIEVED_AT = datetime(2026, 11, 30, 7, 58, tzinfo=timezone.utc)
EFFICACY = config.FUNGICIDE_EFFICACY                       # 0.70 (documented assumption)
COST = config.FUNGICIDE_COST_EUR_HA + config.APPLICATION_COST_EUR_HA  # 45 + 15 = 60 EUR/ha
DECISION_BAND_EUR_HA = 10.0   # = agroduet.engine.fusion.DECISION_BAND_EUR_HA and src/economics.js (tested)

NOTE = ("Illustrative mock data for PWA development (?mock=1). Hand-chosen values built with "
        "pwa/tools/build_mock.py from agroduet.models; NOT model output, observations or "
        "validation results.")


# ----------------------------------------------------------------------------- formatting (EN)
def _fmt_num(v: float) -> str:
    """Mirror of i18n.js formatParams for English numbers."""
    if abs(v) < 10:
        s = f"{v:.1f}".rstrip("0").rstrip(".")
    else:
        s = f"{v:.0f}"
    return s


def _fmt_eur(v: float, signed: bool) -> str:
    """Mirror of Intl.NumberFormat('en', {style:'currency', currency:'EUR', maximumFractionDigits:0})."""
    r = round(v)
    body = f"€{abs(r):d}"
    if r == 0:
        return body
    if r < 0:
        return "-" + body
    return ("+" if signed else "") + body


def _fmt_date(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{d.strftime('%b')} {d.day}, {d.year}"


def render_en(summary_key: str, params: dict[str, Any]) -> str:
    """Render an English explanation text from the PWA template (same rules as the PWA)."""
    out: dict[str, str] = {}
    for key, value in params.items():
        if key == "disease":
            out[key] = EN[f"disease.{value}"]
        elif isinstance(value, (int, float)) and re.search(r"eur|benefit|cost|loss_eur", key):
            out[key] = _fmt_eur(float(value), signed=bool(re.search(r"net|benefit", key)))
        elif isinstance(value, (int, float)):
            out[key] = _fmt_num(float(value))
        elif isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            out[key] = _fmt_date(value)
        else:
            out[key] = str(value)
    return re.sub(r"\{(\w+)\}", lambda m: out.get(m.group(1), m.group(0)), EN[summary_key])


# ------------------------------------------------------------------------------- building blocks
def D(key: str, value: float, unit: str = "", weight: float = 0.0, source: str = "agroduet-rules") -> Driver:
    """Shorthand for a Driver."""
    return Driver(key=f"driver.{key}", value=value, unit=unit, weight=weight, source=source)


def _level(score: float) -> str:
    """Mock level thresholds (illustrative): < 0.33 low, < 0.66 moderate, else high."""
    return "low" if score < 0.33 else "moderate" if score < 0.66 else "high"


def disease(name: str, on: date, score: float, events: int, forecast: list[float], drivers: list[Driver]) -> DiseaseRisk:
    """DiseaseRisk whose driver weights sum to the score (checked in the tests)."""
    return DiseaseRisk(disease=name, date=on, score=score, level=_level(score), infection_events_14d=events,
                       forecast_scores=forecast, drivers=drivers, source="agroduet-rules")


def economics(yield_potential: float, expected_loss: float, price: float) -> EconomicAssessment:
    """EconomicAssessment with avoidable = loss x efficacy x price and the engine's decision band."""
    avoidable = round(expected_loss * EFFICACY * price, 2)
    net = round(avoidable - COST, 2)
    band = DECISION_BAND_EUR_HA
    decision = "treat" if net > band else "do_not_treat" if net < -band else "borderline"
    return EconomicAssessment(yield_potential_t_ha=yield_potential, expected_loss_t_ha=expected_loss,
                              avoidable_loss_eur_ha=avoidable, treatment_cost_eur_ha=COST,
                              net_benefit_eur_ha=net, price_eur_t=price, decision=decision)


def explanation(summary_key: str, params: dict[str, Any], drivers: list[Driver], sources: list[str],
                limitations: list[str]) -> Explanation:
    """Explanation with EN text; every mock explanation is labelled as mock data."""
    return Explanation(summary_key=summary_key, params=params, text=render_en(summary_key, params),
                       drivers=drivers, data_sources=sources,
                       limitations=["limitation.mock_data", *limitations])


def sources(*ids: str) -> list[DataSourceRef]:
    """DataSourceRef catalogue used by the mock cards."""
    catalogue = {
        "open-meteo-era5": DataSourceRef(
            id="open-meteo-era5", name="ERA5 / ERA5-Land reanalysis via Open-Meteo historical weather API",
            provider="Open-Meteo; ECMWF Copernicus Climate Change Service (C3S)",
            url="https://open-meteo.com/en/docs/historical-weather-api", license="CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/)",
            retrieved_at=RETRIEVED_AT),
        "agroduet-indicators": DataSourceRef(
            id="agroduet-indicators",
            name="AgroDuet drought indicators (SPI-1/SPI-3, soil-moisture percentile, FAO-56 bucket)",
            provider="MB Synergius Lab", license="Apache-2.0"),
        "agroduet-rules": DataSourceRef(
            id="agroduet-rules", name="AgroDuet infection-condition rules (transparent baseline, not NOSTRADAMUS M4)",
            provider="MB Synergius Lab", license="Apache-2.0"),
        "agroduet-gdd": DataSourceRef(
            id="agroduet-gdd", name="AgroDuet thermal-time phenology (growing degree days)",
            provider="MB Synergius Lab", license="Apache-2.0"),
        "nostradamus-germany-dc-s2_l2a": DataSourceRef(
            id="nostradamus-germany-dc-s2_l2a",
            name="Sentinel-2 L2A, NOSTRADAMUS Germany Data Cube (STAC collection s2_l2a)",
            provider="NOSTRADAMUS Data Cube; Copernicus Sentinel-2 (ESA); assets on Microsoft Planetary Computer",
            url=config.NOSTRADAMUS_DC_STAC["germany"],
            license="Contains modified Copernicus Sentinel data (free, full and open data policy)",
            retrieved_at=RETRIEVED_AT, nostradamus_component="Data Cube"),
    }
    return [catalogue[i] for i in ids]


def card(field_id: str, on: date, gs: GrowthStage, drought: DroughtStatus, diseases: list[DiseaseRisk],
         recs: list[Recommendation], overall: str, source_ids: list[str]) -> RiskCard:
    """Assemble a replay-mode RiskCard."""
    return RiskCard(field_id=field_id, date=on, generated_at=GENERATED_AT, growth_stage=gs, drought=drought,
                    diseases=diseases, recommendations=recs, overall_level=overall,
                    data_sources=sources(*source_ids), offline_valid_until=VALID_UNTIL, mode="replay",
                    version="0.1.0")


# ------------------------------------------------------------------------------------ the cards
def _drought_2018(on: date) -> DroughtStatus:
    """Illustrative drought alert (summer 2018 replay)."""
    return DroughtStatus(
        date=on, cdi_class="alert", spi_1=-1.7, spi_3=-1.9, soil_moisture_percentile=4.0, ndvi_anomaly_z=None,
        water_deficit_mm=148.0, outlook_7d="worsening", source="agroduet-indicators",
        drivers=[D("spi_3", -1.9, "", 0.35, "agroduet-indicators"),
                 D("soil_moisture_percentile", 4.0, "%", 0.35, "agroduet-indicators"),
                 D("spi_1", -1.7, "", 0.20, "agroduet-indicators"),
                 D("forecast_precip_7d_mm", 3.0, "mm", 0.10, "external")])


def _diseases_2018(on: date) -> list[DiseaseRisk]:
    """Same (illustrative) weather for both Strenzfeld wheat fields -> same rule output."""
    return [
        disease("septoria_tritici", on, 0.12, 0, [0.10, 0.08, 0.08],
                [D("leaf_wetness_hours_7d", 6, "h", 0.07), D("mean_temp_7d", 19.5, "°C", 0.05), D("rain_events_7d", 0, "", 0.0)]),
        disease("yellow_rust", on, 0.05, 0, [0.04, 0.04, 0.03],
                [D("hours_rh_above_90_7d", 4, "h", 0.04), D("mean_temp_7d", 19.5, "°C", 0.01)]),
        disease("brown_rust", on, 0.38, 1, [0.40, 0.42, 0.42],
                [D("mean_temp_7d", 19.5, "°C", 0.18), D("infection_events_14d", 1, "", 0.12), D("hours_rh_above_90_7d", 4, "h", 0.08)]),
        disease("powdery_mildew", on, 0.22, 0, [0.22, 0.24, 0.24],
                [D("mean_temp_7d", 19.5, "°C", 0.12), D("growth_stage_susceptibility", 0.5, "", 0.10)]),
        disease("fusarium_head_blight", on, 0.04, 0, [0.03, 0.03, 0.03],
                [D("leaf_wetness_hours_7d", 6, "h", 0.04), D("growth_stage_susceptibility", 0.0, "", 0.0)]),
    ]


def _drought_2024(on: date, ndvi_z: float, deficit: float) -> DroughtStatus:
    """Illustrative normal (wet May) conditions."""
    return DroughtStatus(
        date=on, cdi_class="normal", spi_1=1.1, spi_3=0.4, soil_moisture_percentile=68.0, ndvi_anomaly_z=ndvi_z,
        water_deficit_mm=deficit, outlook_7d="stable", source="agroduet-indicators",
        drivers=[D("soil_moisture_percentile", 68.0, "%", -0.20, "agroduet-indicators"),
                 D("spi_1", 1.1, "", -0.15, "agroduet-indicators"),
                 D("spi_3", 0.4, "", -0.10, "agroduet-indicators"),
                 D("ndvi_anomaly_z", ndvi_z, "", -0.05, "nostradamus-datacube")])


def build_cards() -> dict[str, RiskCard]:
    """All mock risk cards keyed by "<field_id>_<YYYY-MM-DD>"."""
    cards: dict[str, RiskCard] = {}
    wheat_price = config.PRICE_EUR_T["winter_wheat"]
    barley_price = config.PRICE_EUR_T["winter_barley"]

    # 1) Drought alert, rainfed winter wheat, 20 June 2018 (replay) -------------------------------
    on = date(2018, 6, 20)
    econ = economics(yield_potential=5.9, expected_loss=0.28, price=wheat_price)   # do_not_treat
    cards[f"dlg-ww-01_{on}"] = card(
        "dlg-ww-01", on,
        GrowthStage(date=on, zadoks=73, label_key="gs.milk_development", gdd_since_sowing=1580.0),
        _drought_2018(on), _diseases_2018(on),
        [
            Recommendation(
                id=f"dlg-ww-01-{on}-brown_rust", kind="no_fungicide", priority=2, target="brown_rust",
                economic=econ, confidence=0.55,
                explanation=explanation(
                    "rec.no_fungicide.drought_limited",
                    {"disease": "brown_rust", "yield_potential_t_ha": 5.9, "net_benefit_eur_ha": econ.net_benefit_eur_ha},
                    [D("yield_potential_t_ha", 5.9, "t/ha", 0.0, "agroduet-indicators"),
                     D("drought_yield_factor", 0.66, "", 0.0, "agroduet-indicators"),
                     D("expected_loss_t_ha", 0.28, "t/ha"), D("net_benefit_eur_ha", econ.net_benefit_eur_ha, "€/ha"),
                     D("mean_temp_7d", 19.5, "°C", 0.18), D("infection_events_14d", 1, "", 0.12)],
                    ["open-meteo-era5", "agroduet-indicators", "agroduet-rules"],
                    ["limitation.rules_not_m4", "limitation.yield_response_heuristic",
                     "limitation.no_eo_before_2020", "limitation.economic_simplified"])),
            Recommendation(
                id=f"dlg-ww-01-{on}-scout-drought", kind="scouting", priority=3, target="drought_symptom",
                confidence=0.7,
                explanation=explanation(
                    "rec.scouting.drought_symptoms", {},
                    [D("spi_3", -1.9, "", 0.35, "agroduet-indicators"),
                     D("soil_moisture_percentile", 4.0, "%", 0.35, "agroduet-indicators"),
                     D("water_deficit_mm", 148.0, "mm", 0.0, "agroduet-indicators")],
                    ["open-meteo-era5", "agroduet-indicators"],
                    ["limitation.no_m1_cdi", "limitation.reanalysis_not_insitu"])),
        ],
        "high", ["open-meteo-era5", "agroduet-indicators", "agroduet-rules", "agroduet-gdd"])

    # 2) Same weather, irrigation-trial wheat: irrigate; same rust pressure is now borderline ------
    # Same loss fraction as card 1 (0.28 / 5.9 = 0.39 / 8.2 = 4.7 % of attainable yield): only the
    # drought-adjusted yield potential differs, which moves the decision from "do not treat" to
    # "borderline" (the cross-domain effect the risk card is meant to show).
    econ = economics(yield_potential=8.2, expected_loss=0.39, price=wheat_price)   # borderline
    cards[f"dlg-ww-02-irr_{on}"] = card(
        "dlg-ww-02-irr", on,
        GrowthStage(date=on, zadoks=73, label_key="gs.milk_development", gdd_since_sowing=1580.0),
        _drought_2018(on), _diseases_2018(on),
        [
            Recommendation(
                id=f"dlg-ww-02-irr-{on}-irrigation", kind="irrigation", priority=1, target="root_zone",
                window_start=on, window_end=on + timedelta(days=2), amount=30.0, confidence=0.6,
                explanation=explanation(
                    "rec.irrigation.apply", {"amount_mm": 30, "window_end": str(on + timedelta(days=2)), "depletion_mm": 148},
                    [D("water_deficit_mm", 148.0, "mm", 0.45, "agroduet-indicators"),
                     D("soil_moisture_percentile", 4.0, "%", 0.25, "agroduet-indicators"),
                     D("forecast_precip_7d_mm", 3.0, "mm", 0.10, "external"),
                     D("readily_available_water_mm", 137.5, "mm", 0.0, "agroduet-indicators")],
                    ["open-meteo-era5", "agroduet-indicators"],
                    ["limitation.irrigation_history_unknown", "limitation.reanalysis_not_insitu",
                     "limitation.thresholds_uncalibrated"])),
            Recommendation(
                id=f"dlg-ww-02-irr-{on}-brown_rust", kind="scouting", priority=2, target="brown_rust",
                economic=econ, confidence=0.45,
                explanation=explanation(
                    "rec.fungicide.borderline_scout", {"disease": "brown_rust", "net_benefit_eur_ha": econ.net_benefit_eur_ha},
                    [D("yield_potential_t_ha", 8.2, "t/ha", 0.0, "agroduet-indicators"),
                     D("expected_loss_t_ha", 0.39, "t/ha"), D("net_benefit_eur_ha", econ.net_benefit_eur_ha, "€/ha"),
                     D("mean_temp_7d", 19.5, "°C", 0.18), D("infection_events_14d", 1, "", 0.12)],
                    ["open-meteo-era5", "agroduet-indicators", "agroduet-rules"],
                    ["limitation.rules_not_m4", "limitation.yield_response_heuristic", "limitation.economic_simplified"])),
        ],
        "high", ["open-meteo-era5", "agroduet-indicators", "agroduet-rules", "agroduet-gdd"])

    # 3) High Septoria risk, rainfed winter wheat, 20 May 2024 (replay) ---------------------------
    on = date(2024, 5, 20)
    econ = economics(yield_potential=9.0, expected_loss=0.62, price=wheat_price)   # treat
    septoria_drivers = [D("infection_events_14d", 3, "", 0.30), D("leaf_wetness_hours_7d", 41, "h", 0.22),
                        D("rain_events_7d", 4, "", 0.17), D("mean_temp_7d", 14.2, "°C", 0.07),
                        D("growth_stage_susceptibility", 1.0, "", 0.05)]
    cards[f"dlg-ww-01_{on}"] = card(
        "dlg-ww-01", on,
        GrowthStage(date=on, zadoks=39, label_key="gs.stem_elongation", gdd_since_sowing=1050.0),
        _drought_2024(on, ndvi_z=0.3, deficit=18.0),
        [
            disease("septoria_tritici", on, 0.81, 3, [0.84, 0.78, 0.70], septoria_drivers),
            disease("yellow_rust", on, 0.41, 1, [0.43, 0.45, 0.44],
                    [D("hours_rh_above_90_7d", 33, "h", 0.16), D("mean_temp_7d", 14.2, "°C", 0.15),
                     D("infection_events_14d", 1, "", 0.10)]),
            disease("powdery_mildew", on, 0.27, 0, [0.26, 0.25, 0.25],
                    [D("growth_stage_susceptibility", 1.0, "", 0.15), D("mean_temp_7d", 14.2, "°C", 0.10),
                     D("hours_rh_above_90_7d", 33, "h", 0.07), D("rain_events_7d", 4, "", -0.05)]),
            disease("brown_rust", on, 0.14, 0, [0.15, 0.16, 0.16],
                    [D("hours_rh_above_90_7d", 33, "h", 0.08), D("mean_temp_7d", 14.2, "°C", 0.06)]),
            disease("fusarium_head_blight", on, 0.09, 0, [0.10, 0.12, 0.15],
                    [D("rain_events_7d", 4, "", 0.06), D("growth_stage_susceptibility", 0.2, "", 0.03)]),
        ],
        [
            Recommendation(
                id=f"dlg-ww-01-{on}-septoria", kind="fungicide", priority=1, target="septoria_tritici",
                window_start=on + timedelta(days=1), window_end=on + timedelta(days=5), economic=econ, confidence=0.62,
                explanation=explanation(
                    "rec.fungicide.treat",
                    {"disease": "septoria_tritici", "window_start": str(on + timedelta(days=1)),
                     "window_end": str(on + timedelta(days=5)), "net_benefit_eur_ha": econ.net_benefit_eur_ha},
                    [*septoria_drivers[:3], septoria_drivers[4],
                     D("yield_potential_t_ha", 9.0, "t/ha", 0.0, "agroduet-indicators"),
                     D("net_benefit_eur_ha", econ.net_benefit_eur_ha, "€/ha")],
                    ["open-meteo-era5", "agroduet-rules", "agroduet-indicators", "nostradamus-germany-dc-s2_l2a"],
                    ["limitation.rules_not_m4", "limitation.reanalysis_not_insitu",
                     "limitation.thresholds_uncalibrated", "limitation.economic_simplified"])),
            Recommendation(
                id=f"dlg-ww-01-{on}-scout-yellow_rust", kind="scouting", priority=2, target="yellow_rust",
                window_start=on, window_end=on + timedelta(days=3), confidence=0.5,
                explanation=explanation(
                    "rec.scouting.check_disease", {"disease": "yellow_rust", "days": 3},
                    [D("hours_rh_above_90_7d", 33, "h", 0.16), D("mean_temp_7d", 14.2, "°C", 0.15),
                     D("infection_events_14d", 1, "", 0.10)],
                    ["open-meteo-era5", "agroduet-rules"],
                    ["limitation.rules_not_m4", "limitation.thresholds_uncalibrated"])),
            Recommendation(
                id=f"dlg-ww-01-{on}-nitrogen", kind="nitrogen_timing", priority=3, target="nitrogen", confidence=0.6,
                explanation=explanation(
                    "rec.nitrogen.no_delay", {"sm_percentile": 68},
                    [D("soil_moisture_percentile", 68.0, "%", 0.0, "agroduet-indicators"),
                     D("forecast_precip_7d_mm", 12.0, "mm", 0.0, "external")],
                    ["open-meteo-era5", "agroduet-indicators"],
                    ["limitation.thresholds_uncalibrated"])),
        ],
        "high", ["open-meteo-era5", "agroduet-indicators", "agroduet-rules", "agroduet-gdd", "nostradamus-germany-dc-s2_l2a"])

    # 4) Winter barley, 20 May 2024: moderate net blotch, borderline economics -> scout ----------
    econ = economics(yield_potential=8.0, expected_loss=0.43, price=barley_price)  # borderline
    cards[f"dlg-wb-01_{on}"] = card(
        "dlg-wb-01", on,
        GrowthStage(date=on, zadoks=55, label_key="gs.heading", gdd_since_sowing=1190.0),
        _drought_2024(on, ndvi_z=0.1, deficit=22.0),
        [
            disease("net_blotch", on, 0.52, 2, [0.55, 0.53, 0.50],
                    [D("leaf_wetness_hours_7d", 41, "h", 0.20), D("infection_events_14d", 2, "", 0.20),
                     D("mean_temp_7d", 14.2, "°C", 0.12)]),
            disease("powdery_mildew", on, 0.24, 0, [0.24, 0.23, 0.23],
                    [D("growth_stage_susceptibility", 0.8, "", 0.14), D("mean_temp_7d", 14.2, "°C", 0.10)]),
            disease("brown_rust", on, 0.16, 0, [0.17, 0.17, 0.18],
                    [D("hours_rh_above_90_7d", 33, "h", 0.09), D("mean_temp_7d", 14.2, "°C", 0.07)]),
            disease("yellow_rust", on, 0.12, 0, [0.12, 0.12, 0.11],
                    [D("hours_rh_above_90_7d", 33, "h", 0.08), D("mean_temp_7d", 14.2, "°C", 0.04)]),
        ],
        [
            Recommendation(
                id=f"dlg-wb-01-{on}-net_blotch", kind="scouting", priority=2, target="net_blotch",
                window_start=on, window_end=on + timedelta(days=3), economic=econ, confidence=0.45,
                explanation=explanation(
                    "rec.fungicide.borderline_scout", {"disease": "net_blotch", "net_benefit_eur_ha": econ.net_benefit_eur_ha},
                    [D("infection_events_14d", 2, "", 0.20), D("leaf_wetness_hours_7d", 41, "h", 0.20),
                     D("yield_potential_t_ha", 8.0, "t/ha", 0.0, "agroduet-indicators"),
                     D("net_benefit_eur_ha", econ.net_benefit_eur_ha, "€/ha")],
                    ["open-meteo-era5", "agroduet-rules", "agroduet-indicators"],
                    ["limitation.rules_not_m4", "limitation.thresholds_uncalibrated", "limitation.economic_simplified"])),
        ],
        "moderate", ["open-meteo-era5", "agroduet-indicators", "agroduet-rules", "agroduet-gdd", "nostradamus-germany-dc-s2_l2a"])
    return cards


def build_fields() -> dict[str, Any]:
    """GeoJSON FeatureCollection like GET /api/v1/fields (properties = FieldParcel minus geometry)."""
    features = []
    for f in config.FIELDS.values():
        features.append({"type": "Feature", "id": f.id, "geometry": f.geometry,
                         "properties": f.model_dump(mode="json", exclude={"geometry"})})
    return {"type": "FeatureCollection", "features": features}


def build_sites() -> list[dict[str, Any]]:
    """list[Site] like GET /api/v1/sites."""
    return [s.model_dump(mode="json") for s in config.SITES.values()]


def build_index(cards: dict[str, RiskCard]) -> dict[str, Any]:
    """Available mock dates per field (used only by the PWA in mock mode)."""
    per_field: dict[str, list[str]] = {fid: [] for fid in config.FIELDS}
    for c in cards.values():
        per_field.setdefault(c.field_id, []).append(c.date.isoformat())
    return {"_note": NOTE, "default_date": "2024-05-20",
            "riskcards": {k: sorted(v) for k, v in per_field.items()}}


def _dump(obj: Any) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=False) + "\n"


def expected_files() -> dict[Path, str]:
    """Map of mock file path -> JSON text."""
    cards = build_cards()
    files = {
        MOCK_DIR / "fields.json": _dump(build_fields()),
        MOCK_DIR / "sites.json": _dump(build_sites()),
        MOCK_DIR / "index.json": _dump(build_index(cards)),
    }
    for name, c in cards.items():
        files[MOCK_DIR / "riskcards" / f"{name}.json"] = _dump(c.model_dump(mode="json"))
    return files


def main(argv: list[str] | None = None) -> int:
    """Write the mock files, or with --check report differences (exit code 1)."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="only compare, do not write")
    args = parser.parse_args(argv)
    files = expected_files()
    stale = [p for p, text in files.items() if not p.exists() or p.read_text(encoding="utf-8") != text]
    if args.check:
        for p in stale:
            print(f"out of date: {p.relative_to(PWA_DIR)}")
        return 1 if stale else 0
    for p, text in files.items():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")
        print(f"wrote {p.relative_to(PWA_DIR)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
