# SPDX-License-Identifier: Apache-2.0
"""Does the drought adjustment of the attainable yield ever change a fungicide decision? (replay search)

AgroDuet's cross-domain idea: the drought class lowers the attainable yield, which lowers the avoidable
loss of every fungicide decision. This script replays risk cards of the rain-fed demo fields with the real
engine (offline: ERA5 cache / committed fixtures, perfect-forecast replay) and, for every disease on every
card, recomputes the economic assessment twice with :func:`agroduet.engine.fusion.economic_assessment`:

* ``with drought``    - the card's drought-adjusted attainable yield (as the engine uses it);
* ``without drought`` - the field's expected yield (drought yield factor 1.0).

It reports how often the decision (treat / borderline / do not treat, +-10 EUR/ha band) differs and lists
every such case with both net benefits. Defaults of :mod:`agroduet.config` are used for price, cost and
efficacy. Everything is a heuristic of the lab prototype; the result describes the engine, it is not a
field validation.

Run from ``prototype/`` (about 10-20 minutes, offline after the ERA5 cache exists)::

    .venv/Scripts/python.exe validation/integration/drought_decision_flips.py

Writes ``validation/results/drought_decision_flips.json``.
"""
from __future__ import annotations

import json
import os
import platform
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

os.environ.setdefault("AGRODUET_OFFLINE", "1")
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agroduet import __version__, config  # noqa: E402
from agroduet.engine import fusion  # noqa: E402

OUT = ROOT / "validation" / "results" / "drought_decision_flips.json"
FIELDS = ("dlg-ww-01", "dlg-wb-01")
YEARS = range(1991, 2026)
FIRST, LAST, STEP_DAYS = (4, 10), (7, 10), 4      # replay window of every season and spacing of the dates
TODAY = date(2026, 11, 30)                        # fixed "today" so that all dates are replays


def season_dates(year: int) -> list[date]:
    d, end = date(year, *FIRST), date(year, *LAST)
    out = []
    while d <= end:
        out.append(d)
        d += timedelta(days=STEP_DAYS)
    return out


def main() -> dict:
    started = datetime.now(timezone.utc).replace(microsecond=0)
    t0 = time.perf_counter()
    cards = errors = penalised = decisions = 0
    flips: list[dict] = []
    by_class: dict[str, int] = {}
    error_samples: list[str] = []
    max_change: dict | None = None
    for fid in FIELDS:
        field = config.FIELDS[fid]
        for year in YEARS:
            for on in season_dates(year):
                try:
                    card = fusion.build_risk_card(field, on, today_override=TODAY)
                except Exception as exc:  # noqa: BLE001 - counted and reported, not hidden
                    errors += 1
                    if len(error_samples) < 5:
                        error_samples.append(f"{fid} {on}: {type(exc).__name__}: {exc}"[:200])
                    continue
                cards += 1
                cls = card.drought.cdi_class
                by_class[cls] = by_class.get(cls, 0) + 1
                factor = fusion.drought_yield_factor(cls, card.growth_stage.zadoks, irrigated=field.irrigated)
                with_y = round(float(field.expected_yield_t_ha) * factor, 3)
                if factor < 1.0:
                    penalised += 1
                for risk in card.diseases:
                    decisions += 1
                    e_with = fusion.economic_assessment(field, risk, card.growth_stage, with_y)
                    e_without = fusion.economic_assessment(field, risk, card.growth_stage, float(field.expected_yield_t_ha))
                    change = round(e_without.net_benefit_eur_ha - e_with.net_benefit_eur_ha, 2)
                    row = {"field": fid, "date": on.isoformat(), "cdi_class": cls, "zadoks": card.growth_stage.zadoks,
                           "disease": risk.disease, "score": risk.score, "yield_factor": round(factor, 3),
                           "yield_with_drought_t_ha": with_y,
                           "net_with_drought_eur_ha": e_with.net_benefit_eur_ha,
                           "net_without_drought_eur_ha": e_without.net_benefit_eur_ha,
                           "decision_with_drought": e_with.decision, "decision_without_drought": e_without.decision}
                    if max_change is None or change > max_change["drought_lowered_net_by_eur_ha"]:
                        max_change = {**row, "drought_lowered_net_by_eur_ha": change}
                    if e_with.decision != e_without.decision:
                        flips.append(row)
            print(f"{fid} {year}: cards {cards}, flips {len(flips)}", flush=True)
    result = {
        "description": "Replay search: does the drought-adjusted attainable yield change any fungicide decision? "
                       "Each disease on each replay card is assessed with and without the drought yield factor "
                       "(fusion.economic_assessment, config defaults for price/cost/efficacy).",
        "generated_at": started.isoformat(), "runtime_s": round(time.perf_counter() - t0, 1),
        "agroduet_version": __version__, "python": platform.python_version(),
        "offline": os.getenv("AGRODUET_OFFLINE") == "1",
        "design": {"fields": list(FIELDS), "years": [YEARS.start, YEARS.stop - 1],
                   "window": f"{FIRST[1]:02d}.{FIRST[0]:02d}.-{LAST[1]:02d}.{LAST[0]:02d}., every {STEP_DAYS} days",
                   "weather": "ERA5 / ERA5-Land via Open-Meteo (on-disk cache), replay = observed next days as forecast",
                   "economics": {"price_eur_t": {f: fusion.default_price(config.FIELDS[f].crop) for f in FIELDS},
                                 "treatment_cost_eur_ha": fusion.default_treatment_cost(),
                                 "efficacy": config.FUNGICIDE_EFFICACY, "band_eur_ha": fusion.DECISION_BAND_EUR_HA}},
        "cards": cards, "card_errors": errors, "card_error_samples": error_samples,
        "cards_by_drought_class": by_class,
        "cards_with_drought_yield_penalty": penalised,
        "disease_decisions": decisions,
        "decisions_changed_by_drought": len(flips),
        "flips": flips,
        "largest_drought_effect_on_net_benefit": max_change,
        "limits": "Uncalibrated heuristics (disease rules, loss functions, drought penalties, assumed expected "
                  "yields); ERA5 reanalysis, not field data; rain-fed demo fields only; one decision per disease "
                  "(no combined spray).",
    }
    OUT.write_text(json.dumps(result, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({k: result[k] for k in ("cards", "card_errors", "cards_with_drought_yield_penalty",
                                              "disease_decisions", "decisions_changed_by_drought")}))
    return result


if __name__ == "__main__":
    main()
