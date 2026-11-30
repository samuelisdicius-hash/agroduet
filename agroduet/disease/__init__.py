# SPDX-License-Identifier: Apache-2.0
"""Cereal disease risk and crop phenology (AgroDuet module B2).

* :mod:`.phenology` - photo-vernal-thermal-time growth-stage model (Zadoks), DWD-calibrated.
* :mod:`.phenology_calibration` - calibration / held-out validation against DWD observations.
* :mod:`.rules` - transparent, literature-based infection-condition rules (``"agroduet-rules"``).
* :mod:`.m4_adapter` - reader for NOSTRADAMUS M4 disease-risk rasters (``"nostradamus-m4"``).

Submodules are not imported here so that ``import agroduet.disease`` stays light (rasterio is only
loaded when the M4 adapter is used).
"""
