# SPDX-License-Identifier: Apache-2.0
"""Drought early-warning indicators of AgroDuet (until NOSTRADAMUS M1 CDI outputs are available).

* :mod:`agroduet.drought.spi` - daily SPI (gamma + probability-of-zero mixture);
* :mod:`agroduet.drought.indicators` - soil-moisture percentile, NDVI anomaly, FAO-56 water balance,
  EDO Combined Drought Indicator classification and the field-level :func:`drought_status`.
"""
from .indicators import (
    DroughtAssessment,
    assess_drought,
    classify_cdi,
    drought_class_from_m1,
    drought_status,
    indicator_series,
    ndvi_anomaly_z,
    root_zone_soil_moisture,
    soil_moisture_percentile,
    water_balance,
)
from .spi import spi

__all__ = [
    "DroughtAssessment",
    "assess_drought",
    "classify_cdi",
    "drought_class_from_m1",
    "drought_status",
    "indicator_series",
    "ndvi_anomaly_z",
    "root_zone_soil_moisture",
    "soil_moisture_percentile",
    "spi",
    "water_balance",
]
