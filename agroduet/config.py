# SPDX-License-Identifier: Apache-2.0
"""Static configuration: demonstration sites, demo fields, endpoints and economic defaults.

All endpoints and secrets are configurable through environment variables (no hard-coded secrets,
portable across NOSTRADAMUS execution options A-C). Coordinates of the demo fields are
approximate placeholders near the official demonstration sites; real plot geometries will be
provided by DLG / ECoE during Sprint 1 onboarding.
"""
from __future__ import annotations

import os
from datetime import date
from pathlib import Path

from .models import FieldParcel, Site

ROOT_DIR = Path(__file__).resolve().parent.parent
CACHE_DIR = Path(os.getenv("AGRODUET_CACHE_DIR", ROOT_DIR / ".cache"))
FIXTURE_DIR = ROOT_DIR / "tests" / "fixtures"
OFFLINE = os.getenv("AGRODUET_OFFLINE", "0") == "1"   # use only cache/fixtures, never the network

# --- External / platform endpoints (override via env) -------------------------------------------
OPEN_METEO_ARCHIVE_URL = os.getenv("OPEN_METEO_ARCHIVE_URL", "https://archive-api.open-meteo.com/v1/archive")
OPEN_METEO_FORECAST_URL = os.getenv("OPEN_METEO_FORECAST_URL", "https://api.open-meteo.com/v1/forecast")

# NOSTRADAMUS Data Cube Explorer STAC endpoints (public discovery; assets signed via Planetary Computer)
NOSTRADAMUS_DC_STAC = {
    "germany": os.getenv("NOSTRADAMUS_DC_STAC_DE", "https://germany-dc.nostradamus-platform.eu/explorer/stac"),
    "cyprus": os.getenv("NOSTRADAMUS_DC_STAC_CY", "https://cyprus-dc.nostradamus-platform.eu/explorer/stac"),
    "switzerland": os.getenv("NOSTRADAMUS_DC_STAC_CH", "https://switzerland-dc.nostradamus-platform.eu/explorer/stac"),
}
# NOSTRADAMUS IoT Observatory (credentials are issued at onboarding; never commit keys)
IOTO_BASE_URL = os.getenv("NOSTRADAMUS_IOTO_URL", "")
IOTO_API_KEY = os.getenv("NOSTRADAMUS_IOTO_API_KEY", "")
# Optional MQTT broker of the IoTO Edge Gateway
MQTT_HOST = os.getenv("AGRODUET_MQTT_HOST", "localhost")
MQTT_PORT = int(os.getenv("AGRODUET_MQTT_PORT", "1883"))

# --- Economic defaults (documented assumptions; user-adjustable in the PWA) -----------------------
PRICE_EUR_T = {
    "winter_wheat": float(os.getenv("PRICE_WHEAT_EUR_T", "210")),
    "winter_barley": float(os.getenv("PRICE_BARLEY_EUR_T", "190")),
    "spring_barley": float(os.getenv("PRICE_BARLEY_EUR_T", "190")),
    "grain_maize": float(os.getenv("PRICE_MAIZE_EUR_T", "190")),
}
FUNGICIDE_COST_EUR_HA = float(os.getenv("FUNGICIDE_COST_EUR_HA", "45"))   # product, one pass
APPLICATION_COST_EUR_HA = float(os.getenv("APPLICATION_COST_EUR_HA", "15"))  # machinery + labour
FUNGICIDE_EFFICACY = float(os.getenv("FUNGICIDE_EFFICACY", "0.70"))        # share of loss avoided

# --- Sites --------------------------------------------------------------------------------------
SITES: dict[str, Site] = {
    "dlg-bernburg": Site(
        id="dlg-bernburg",
        name="DLG International Crop Production Center (IPZ), Bernburg-Strenzfeld",
        country="DE",
        lat=51.812,
        lon=11.707,
        elevation_m=80,
        timezone="Europe/Berlin",
        role="primary",
        notes="Rain shadow of the Harz; 511 mm/yr; 10.1 C; loess black earth (Chernozem), FC ~250 mm.",
    ),
    "ari-acheleia": Site(
        id="ari-acheleia",
        name="ARI Acheleia Experimental Station (Morokampos), Paphos",
        country="CY",
        lat=34.727,
        lon=32.470,
        elevation_m=60,
        timezone="Asia/Nicosia",
        role="secondary",
        notes="Mediterranean; 420 mm/yr (90% Oct-Mar); clay loam, alkaline; weak connectivity.",
    ),
}


def _rect(lat: float, lon: float, d_lat: float, d_lon: float) -> dict:
    """Closed GeoJSON polygon (lon, lat order) with SW corner at (lat, lon)."""
    return {
        "type": "Polygon",
        "coordinates": [[
            [lon, lat], [lon + d_lon, lat], [lon + d_lon, lat + d_lat], [lon, lat + d_lat], [lon, lat],
        ]],
    }


# Demo fields. sowing_date is the CURRENT season's sowing date; for replay of another season the
# engine uses the same month/day in the autumn (or winter, for Cyprus) preceding the replay date.
#
# ASSUMPTIONS (not measured, not farm-reported; to be replaced with DLG / ARI-ECoE records in Sprint 1-3):
# * expected_yield_t_ha (9.0 / 9.5 / 8.0 / 2.8 t/ha) - the attainable yield of a normal season. These are
#   placeholder values chosen for an intensively managed trial station on loess black earth (DLG) and a
#   rain-fed Mediterranean barley field (Acheleia); they are NOT derived from statistics. They are above the
#   official district averages of recent years (Salzlandkreis winter wheat, Statistisches Landesamt
#   Sachsen-Anhalt, values not redistributed here). Every avoidable loss in EUR/ha scales linearly with
#   them, so they drive all fungicide decisions (limitation key limit.expected_yield_assumption).
# * soil_field_capacity_mm - 250 mm for the DLG loess black earth follows the site description (FC ~250 mm);
#   150 mm for the Acheleia clay loam is a placeholder assumption without a site measurement.
# * geometries - approximate placeholder rectangles near the demonstration sites.
FIELDS: dict[str, FieldParcel] = {
    "dlg-ww-01": FieldParcel(
        id="dlg-ww-01", name="Strenzfeld winter wheat (demo)", site_id="dlg-bernburg",
        crop="winter_wheat", sowing_date=date(2025, 10, 8),
        geometry=_rect(51.8095, 11.7010, 0.00225, 0.00436), area_ha=7.5,
        irrigated=False, expected_yield_t_ha=9.0, soil_field_capacity_mm=250,
    ),
    "dlg-ww-02-irr": FieldParcel(
        id="dlg-ww-02-irr", name="Strenzfeld winter wheat, irrigation trial (demo)", site_id="dlg-bernburg",
        crop="winter_wheat", sowing_date=date(2025, 10, 8),
        geometry=_rect(51.8125, 11.7060, 0.00180, 0.00290), area_ha=4.0,
        irrigated=True, expected_yield_t_ha=9.5, soil_field_capacity_mm=250,
    ),
    "dlg-wb-01": FieldParcel(
        id="dlg-wb-01", name="Strenzfeld winter barley (demo)", site_id="dlg-bernburg",
        crop="winter_barley", sowing_date=date(2025, 9, 24),
        geometry=_rect(51.8150, 11.7000, 0.00200, 0.00360), area_ha=5.6,
        irrigated=False, expected_yield_t_ha=8.0, soil_field_capacity_mm=250,
    ),
    "ach-wb-01": FieldParcel(
        id="ach-wb-01", name="Acheleia barley, replication context (demo)", site_id="ari-acheleia",
        crop="winter_barley", sowing_date=date(2025, 11, 20),
        geometry=_rect(34.7260, 32.4690, 0.00250, 0.00300), area_ha=6.9,
        irrigated=False, expected_yield_t_ha=2.8, soil_field_capacity_mm=150,
    ),
}
