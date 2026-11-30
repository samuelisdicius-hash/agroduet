# SPDX-License-Identifier: Apache-2.0
"""Data access layer of AgroDuet.

* ``agroduet.data.weather``  - Open-Meteo ERA5 / ERA5-Land archive + forecast (B1), on-disk cache.
* ``agroduet.data.stac_eo`` / ``eo_backends`` - NOSTRADAMUS Data Cube STAC discovery and EO (B3).
* ``agroduet.data.ioto``     - NOSTRADAMUS IoT Observatory adapter (B4).

Sub-modules are imported explicitly by their users; this package ``__init__`` deliberately imports
nothing so that a light-weight edge node does not pull in heavy optional dependencies.
"""
