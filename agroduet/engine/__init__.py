# SPDX-License-Identifier: Apache-2.0
"""AgroDuet fusion engine (work package B5).

* :mod:`agroduet.engine.fusion` - drought x disease x economics -> explainable field risk card;
* :mod:`agroduet.engine.explain` - EN / DE / LT / EL rendering of explanation templates;
* :mod:`agroduet.engine.timeseries` - daily indicator series for charts.
"""
from .explain import render
from .fusion import build_risk_card, economic_assessment, yield_potential

__all__ = ["build_risk_card", "economic_assessment", "render", "yield_potential"]
