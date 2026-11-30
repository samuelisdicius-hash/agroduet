# SPDX-License-Identifier: Apache-2.0
"""Integration run: build the reference risk cards (seven replays + one live card) with the REAL B1/B2/B3 code and check them.

Cases (field, date):

* ``dlg-ww-01`` 2018-06-20 - drought summer 2018 (replay)
* ``dlg-ww-01`` 2024-05-20 - spring 2024 (replay; Sentinel-2 NDVI from the NOSTRADAMUS Germany Data Cube)
* ``dlg-wb-01`` 2024-04-25 - winter barley at booting (replay)
* ``dlg-ww-02-irr`` 2018-06-20 - irrigated plot in the 2018 drought (irrigation advice if depleted)
* ``ach-wb-01`` 2025-02-20 - Cyprus digital-replication site (replay)
* ``dlg-ww-01`` today - live card (needs the network: Open-Meteo forecast; skipped with ``--offline``)

Nothing is stubbed: :func:`agroduet.engine.fusion.build_risk_card` loads ERA5 / ERA5-Land weather through
``agroduet.data.weather`` (on-disk cache, else fixtures when ``AGRODUET_OFFLINE=1``), NDVI through
``agroduet.data.eo_backends`` (B3 cache, else the committed fixture) and runs B1 drought indicators and
B2 phenology / disease rules. Outputs (all numbers computed by this run):

* ``validation/results/cards/<field>_<date>.json`` - the RiskCard exactly as the API returns it (``lang=en``);
* ``validation/results/cards/<field>_<date>.texts.json`` - every recommendation text rendered in EN/DE/LT/EL;
* ``validation/results/cards/summary.json`` - key values and the automatic plausibility checks below.

Automatic checks per card: schema round trip, no NaN/inf anywhere, every emitted i18n key present in all
four catalogues, no unresolved ``{placeholder}`` in any rendered text, the non-English texts differ from
English, scores within [0, 1]. The checks are recorded, not asserted, so a failing check is visible in the
summary instead of aborting the run (exit code 1 if any check fails).

Run from ``prototype/``: ``.venv/Scripts/python.exe validation/integration/build_cards.py [--offline]``
"""
from __future__ import annotations

import argparse
import json
import math
import os
import platform
import re
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

OUT_DIR = ROOT / "validation" / "results" / "cards"
LANGS = ("en", "de", "lt", "el")
REPLAY_CASES: tuple[tuple[str, date], ...] = (
    ("dlg-ww-01", date(2018, 6, 20)),
    ("dlg-ww-01", date(2024, 5, 20)),
    ("dlg-wb-01", date(2024, 4, 25)),
    ("dlg-ww-02-irr", date(2018, 6, 20)),
    ("ach-wb-01", date(2025, 2, 20)),
    # added 2026-11-30 after the review: the first irrigation advice of the irrigated plot in June 2018 under
    # the assumed-irrigation water balance, and a replay in which the drought adjustment changes a fungicide
    # decision (found by validation/integration/drought_decision_flips.py)
    ("dlg-ww-02-irr", date(2018, 6, 21)),
    ("dlg-ww-01", date(2003, 6, 9)),
)
LIVE_FIELD = "dlg-ww-01"
_PLACEHOLDER = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*(?::[^{}]*)?\}")


def _non_finite_paths(obj: Any, path: str = "$") -> list[str]:
    """JSON paths of NaN / inf floats (the API would serialise them as invalid JSON or null)."""
    bad: list[str] = []
    if isinstance(obj, float) and not math.isfinite(obj):
        bad.append(path)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            bad += _non_finite_paths(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            bad += _non_finite_paths(v, f"{path}[{i}]")
    return bad


def _emitted_keys(card: Any, explain: Any) -> set[str]:
    keys: set[str] = {card.growth_stage.label_key, f"drought.{card.drought.cdi_class}",
                      f"drought.outlook.{card.drought.outlook_7d}"}
    keys |= {f"disease.{d.disease}" for d in card.diseases} | {f"level.{d.level}" for d in card.diseases}
    keys |= {d.key for d in card.drought.drivers}
    for d in card.diseases:
        keys |= {x.key for x in d.drivers}
    for rec in card.recommendations:
        e = rec.explanation
        keys |= {e.summary_key, *e.limitations, *(x.key for x in e.drivers)}
        keys |= {v for v in e.params.values() if isinstance(v, str) and explain.has_key(v)}
    return keys


def check_card(card: Any, texts: dict[str, dict[str, str]], explain: Any, models: Any) -> dict[str, Any]:
    """Automatic plausibility checks (recorded in the summary)."""
    payload = json.loads(card.model_dump_json())
    models.RiskCard.model_validate(payload)  # schema round trip (raises if invalid)
    catalogs = {lang: explain.catalog(lang) for lang in LANGS}
    raw = {lang: explain._load(lang) for lang in LANGS}  # noqa: SLF001 - language files without EN merge
    keys = _emitted_keys(card, explain)
    missing = {lang: sorted(k for k in keys if k not in raw[lang]) for lang in LANGS}
    unresolved = sorted({f"{lang}:{rid}" for rid, per in texts.items() for lang, t in per.items()
                         if _PLACEHOLDER.search(t)})
    untranslated = sorted({f"{lang}:{rid}" for rid, per in texts.items() for lang in LANGS[1:]
                           if per.get(lang) == per.get("en")})
    scores_ok = all(0.0 <= d.score <= 1.0 and all(0.0 <= s <= 1.0 for s in d.forecast_scores)
                    for d in card.diseases)
    checks = {
        "schema_round_trip": True,
        "no_nan_or_inf": not _non_finite_paths(payload),
        "all_keys_in_all_catalogues": not any(missing.values()),
        "no_unresolved_placeholders": not unresolved,
        "texts_translated": not untranslated,
        "scores_within_0_1": scores_ok,
        "has_recommendation": bool(card.recommendations),
    }
    detail = {"non_finite": _non_finite_paths(payload), "missing_keys": {k: v for k, v in missing.items() if v},
              "unresolved": unresolved, "untranslated": untranslated, "n_keys_checked": len(keys)}
    return {"passed": all(checks.values()), "checks": checks, "detail": detail,
            "catalog_sizes": {lang: len(c) for lang, c in catalogs.items()}}


def summarize(card: Any) -> dict[str, Any]:
    """Key values of a card for the summary file."""
    dr = card.drought
    recs = []
    for r in card.recommendations:
        e = r.economic
        recs.append({
            "kind": r.kind, "target": r.target, "priority": r.priority, "confidence": r.confidence,
            "amount": r.amount, "window": [str(r.window_start) if r.window_start else None,
                                           str(r.window_end) if r.window_end else None],
            "decision": e.decision if e else None, "net_benefit_eur_ha": e.net_benefit_eur_ha if e else None,
            "yield_potential_t_ha": e.yield_potential_t_ha if e else None,
            "limitations": r.explanation.limitations, "text_en": r.explanation.text,
        })
    return {
        "mode": card.mode, "overall_level": card.overall_level,
        "growth_stage": {"zadoks": card.growth_stage.zadoks, "label_key": card.growth_stage.label_key,
                         "gdd_since_sowing": card.growth_stage.gdd_since_sowing},
        "drought": {"cdi_class": dr.cdi_class, "spi_1": dr.spi_1, "spi_3": dr.spi_3,
                    "soil_moisture_percentile": dr.soil_moisture_percentile, "ndvi_anomaly_z": dr.ndvi_anomaly_z,
                    "water_deficit_mm": dr.water_deficit_mm, "outlook_7d": dr.outlook_7d, "source": dr.source},
        "diseases": [{"disease": d.disease, "score": d.score, "level": d.level,
                      "infection_events_14d": d.infection_events_14d, "forecast_scores": d.forecast_scores,
                      "source": d.source} for d in card.diseases],
        "recommendations": recs,
        "data_sources": [s.id for s in card.data_sources],
    }


def build_case(field_id: str, on: date, fusion: Any, explain: Any, models: Any, config: Any) -> dict[str, Any]:
    field = config.FIELDS[field_id]
    t0 = time.perf_counter()
    cards = {lang: fusion.build_risk_card(field, on, lang=lang) for lang in LANGS}
    runtime = time.perf_counter() - t0
    card = cards["en"]
    texts: dict[str, dict[str, str]] = {}
    for lang, c in cards.items():
        for rec in c.recommendations:
            texts.setdefault(rec.id, {})[lang] = rec.explanation.text or ""
    ndvi = fusion.load_ndvi(field, on)
    factor = fusion.drought_yield_factor(card.drought.cdi_class, card.growth_stage.zadoks, irrigated=False)
    drought_effect = []
    for risk in card.diseases:      # every fungicide decision with and without the drought yield factor
        if field.irrigated:
            break
        e_with = fusion.economic_assessment(field, risk, card.growth_stage, field.expected_yield_t_ha * factor)
        e_without = fusion.economic_assessment(field, risk, card.growth_stage, field.expected_yield_t_ha)
        drought_effect.append({"disease": risk.disease, "yield_factor": round(factor, 3),
                               "net_with_drought_eur_ha": e_with.net_benefit_eur_ha,
                               "net_without_drought_eur_ha": e_without.net_benefit_eur_ha,
                               "decision_with_drought": e_with.decision, "decision_without_drought": e_without.decision})
    stem = f"{field_id}_{on.isoformat()}"
    (OUT_DIR / f"{stem}.json").write_text(card.model_dump_json(indent=2) + "\n", encoding="utf-8")
    (OUT_DIR / f"{stem}.texts.json").write_text(json.dumps(texts, indent=2, ensure_ascii=False) + "\n",
                                                encoding="utf-8")
    return {
        "field_id": field_id, "date": on.isoformat(), "file": f"cards/{stem}.json",
        "texts_file": f"cards/{stem}.texts.json",
        "runtime_s_4_languages": round(runtime, 2),
        "ndvi_input": None if ndvi is None else {
            "origin": ndvi.attrs.get("ndvi_origin"), "n_scenes": int(len(ndvi)),
            "n_valid": int(ndvi["ndvi_mean"].notna().sum()), "last_scene": str(ndvi.index.max().date()),
            "used_by_card": fusion.ndvi_contributes(ndvi, on)},
        **summarize(card),
        "drought_effect_on_fungicide_decisions": drought_effect,
        "checks": check_card(card, texts, explain, models),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--offline", action="store_true", help="set AGRODUET_OFFLINE=1 and skip the live card")
    args = parser.parse_args(argv)
    if args.offline:
        os.environ["AGRODUET_OFFLINE"] = "1"
    # import after the environment is final (config reads AGRODUET_OFFLINE at import time)
    from agroduet import __version__, config, models
    from agroduet.engine import explain, fusion

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    started = datetime.now(timezone.utc).replace(microsecond=0)
    results = [build_case(fid, on, fusion, explain, models, config) for fid, on in REPLAY_CASES]
    live_note = None
    if args.offline or config.OFFLINE:
        live_note = "live card skipped (offline run)"
    else:
        today = fusion.today(config.FIELDS[LIVE_FIELD])   # local date at the field site (weather contract)
        try:
            results.append(build_case(LIVE_FIELD, today, fusion, explain, models, config))
        except Exception as exc:  # noqa: BLE001 - recorded, not hidden
            live_note = f"live card failed: {type(exc).__name__}: {exc}"
    summary = {
        "description": "Reference risk cards built with the real B1/B2/B3 implementations (see build_cards.py).",
        "generated_at": started.isoformat(), "agroduet_version": __version__,
        "python": platform.python_version(), "offline": bool(config.OFFLINE),
        "env": {k: os.getenv(k) for k in ("AGRODUET_OFFLINE", "AGRODUET_RISKCARD_EO", "AGRODUET_M1_TEMPLATE",
                                          "AGRODUET_M4_TEMPLATE")},
        "live_note": live_note,
        "all_checks_passed": all(r["checks"]["passed"] for r in results),
        "cards": results,
    }
    (OUT_DIR / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    for r in results:
        recs = "; ".join(f"{x['kind']}({x['target']})" + (f" {x['decision']} {x['net_benefit_eur_ha']:+.0f} EUR/ha"
                                                          if x["decision"] else "")
                         + (f" {x['amount']:.0f} mm" if x["amount"] else "") for x in r["recommendations"])
        print(f"{r['field_id']} {r['date']} [{r['mode']}] Z{r['growth_stage']['zadoks']} "
              f"drought={r['drought']['cdi_class']} overall={r['overall_level']} checks="
              f"{'ok' if r['checks']['passed'] else 'FAILED ' + str(r['checks']['checks'])} | {recs}")
    if live_note:
        print(live_note)
    return 0 if summary["all_checks_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
