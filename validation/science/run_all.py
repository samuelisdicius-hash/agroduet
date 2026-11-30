# SPDX-License-Identifier: Apache-2.0
"""Run all scientific-validation analyses (S1-S6) and collect the headline numbers.

Run from ``prototype/``: ``.venv/Scripts/python.exe validation/science/run_all.py``

* S1 ``spi_reference_check.py`` - SPI vs. two independent implementations
* S2 ``drought_backtest.py``    - drought detection 1991-2025 vs. documented years, DWD soil moisture,
                                  DWD precipitation and official yields (+ ERA5 vs. rain-gauge input check)
* S3 ``phenology_check.py``     - growth-stage dates vs. DWD phenological observations
* S4 ``disease_plausibility.py``- seasonal septoria / yellow-rust indices 2015-2025 (plausibility only)
* S5 ``cyprus_dry_run.py``      - Cyprus digital-replication dry run 2019/20-2024/25
* S6 ``ndvi_summary.py``        - Sentinel-2 NDVI series of the demo fields

Writes ``validation/results/science_summary.json``: every number in it is copied programmatically from the
evidence files listed next to it (no hand-entered values). Network is needed once for the DWD / Statistisches
Landesamt downloads and the hourly weather cache; afterwards ``AGRODUET_OFFLINE=1`` works.
"""
from __future__ import annotations

import importlib
import time
import traceback

from _common import RESULTS, header, rel, setup_stdout, write_json

ANALYSES = (("S1", "spi_reference_check"), ("S2", "drought_backtest"), ("S3", "phenology_check"),
            ("S4", "disease_plausibility"), ("S5", "cyprus_dry_run"), ("S6", "ndvi_summary"))


def _r(x, nd=3):
    return None if x is None else round(float(x), nd)


def headline(sid: str, res: dict) -> dict:
    if sid == "S1":
        s = res["requested_summary_1991_2025"]
        return {"evidence": "validation/results/science_spi_reference.json",
                **{f"{scale}_{ref}": {"pearson_r": _r(v["pearson_r"], 5), "mae": v["mae"], "max_abs_diff": v["max_abs_diff"],
                                      "n_days": v["n_days"]}
                   for scale, block in s.items() for ref, v in block.items()},
                "spi3_share_below_minus1_calibration": _r(res["scales"]["spi_90d"]["distribution_check_calibration_period"]["share_below"]["below_-1.0"])}
    if sid == "S2":
        v = res["verification"]
        cp = v["contingency_primary"]
        ic = res["input_check_era5_vs_gauge"]
        return {"evidence": "validation/results/science_drought_backtest.json",
                "replica_check": f"{res['replica_check']['class_identical']}/{res['replica_check']['n_days_checked']} classes identical",
                "false_alarms_vs_R1_cross_check": v["false_alarms_vs_R1_cross_check"],
                "agroduet_drought_seasons": v["agroduet_drought_seasons"],
                **{k: {"observed_yes": c["years_observed_yes"], "hit_rate": _r(c["hit_rate_pod"]),
                       "false_alarm_rate": _r(c["false_alarm_rate_pofd"]), "false_alarm_ratio": _r(c["false_alarm_ratio_far"])}
                   for k, c in cp.items()},
                "spearman_sm_pct_vs_dwd_soil": _r(v["spearman_vs_dwd_soil_bfwl"]["sm_pct_mean"]["rho"]),
                "yield_state_vs_days_warning_alert_spearman": _r(v["yield_anomaly_correlations"]["state_1996_2025"]["days_warning_or_alert"]["spearman"]["rho"]),
                "yield_state_vs_days_warning_alert_p": _r(v["yield_anomaly_correlations"]["state_1996_2025"]["days_warning_or_alert"]["spearman"]["p"], 4),
                "era5_vs_gauge_annual_bias_pct": _r(ic["annual_bias_pct_1991_2020"], 1),
                "era5_vs_gauge_spi3_r": _r(ic["spi3_daily"]["r"])}
    if sid == "S3":
        sm = res["station_mode"]["errors_pred_minus_obs_days"]
        pm = res["product_mode"]["errors_pred_minus_obs_median_days"]
        pick = lambda b: {st: {"n": v["n"], "mae": _r(v["mae"], 1), "bias": _r(v["bias"], 1)} for st, v in b.items()}  # noqa: E731
        return {"evidence": "validation/results/science_phenology_dwd.json",
                "stations_within_40km": res["data"]["n_stations"],
                "station_mode_independent_1992_2004": pick(sm["independent_1992_2004"]),
                "station_mode_b2_heldout": pick(sm["b2_heldout_2018_2024_2025"]),
                "station_mode_in_sample": pick(sm["b2_calibration_years_in_sample"]),
                "product_mode_independent_1992_2004": pick(pm["independent_1992_2004"]),
                "product_mode_all_years": pick(pm["all"])}
    if sid == "S4":
        return {"evidence": "validation/results/science_disease_plausibility.json",
                "ranking": res["ranking"], "documented_summary": res["documented_summary"],
                "septoria_vs_leaf_wet_hours_spearman": _r(res["driver_correlations"]["septoria_mean_vs_leaf_wet_hours"]["rho"]),
                "card_path_max_abs_diff": res["consistency_checks"]["risk_card_path_vs_season_series"]["max_abs_diff"]}
    if sid == "S5":
        return {"evidence": "validation/results/science_cyprus_dry_run.json",
                "era5_annual_mean_mm": _r(res["rain_regime"]["era5_annual_mean_1991_2020_mm"], 0),
                "era5_oct_mar_share": _r(res["rain_regime"]["era5_oct_mar_share"]),
                "seasons": [{k: s[k] for k in ("season", "precip_nov_may_mm", "days_watch", "days_warning", "gs51_date", "gs87_date")}
                            for s in res["seasons"]],
                "engine": res["engine_summary"]}
    if sid == "S6":
        f = res["fields"]["dlg-ww-01"]
        return {"evidence": "validation/results/science_ndvi_summary.json",
                "acquisitions": f["acquisitions"], "valid_scenes": f["valid_scenes"], "period": [f["first"], f["last"]],
                "valid_scenes_per_year": f["valid_scenes_per_year"], "anomaly_computable": f["anomaly_z_computable"]["n"],
                "peaks": {y: (p["peak_date"], _r(p["peak_ndvi"], 2), p["profile_label_heuristic"]) for y, p in f["seasonal_profile_per_year"].items()},
                "coverage": res["coverage_facts"]}
    return {}


def main() -> dict:
    setup_stdout()
    summary = {**header("validation/science/run_all.py", "headline numbers of S1-S6 (copied from the evidence files)"),
               "analyses": {}}
    for sid, mod_name in ANALYSES:
        t0 = time.perf_counter()
        try:
            mod = importlib.import_module(mod_name)
            res = mod.main()
            summary["analyses"][sid] = {"script": f"validation/science/{mod_name}.py", "status": "ok",
                                        "runtime_s": round(time.perf_counter() - t0, 1), **headline(sid, res)}
        except Exception as exc:  # noqa: BLE001 - one failing analysis must not hide the others
            summary["analyses"][sid] = {"script": f"validation/science/{mod_name}.py", "status": "error",
                                        "error": f"{type(exc).__name__}: {exc}", "traceback": traceback.format_exc()[-2000:]}
        print(sid, summary["analyses"][sid]["status"], summary["analyses"][sid].get("runtime_s"))
    out = RESULTS / "science_summary.json"
    write_json(out, summary)
    print("written:", rel(out))
    return summary


if __name__ == "__main__":
    main()
