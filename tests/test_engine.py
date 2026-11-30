# SPDX-License-Identifier: Apache-2.0
"""Tests of the B5 fusion engine (agroduet.engine.fusion / explain / timeseries).

All tests run offline and do not depend on the B1/B2/B3 implementations: the provider wrappers of
``agroduet.engine.fusion`` are monkeypatched with synthetic data (``FakeWorld``).
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field as dc_field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from agroduet import config
from agroduet.engine import explain, fusion, timeseries
from agroduet.models import DiseaseRisk, Driver, DroughtStatus, GrowthStage, RiskCard

TODAY = date(2026, 11, 30)
WHEAT = config.FIELDS["dlg-ww-01"]          # rain-fed winter wheat, 9.0 t/ha, FC 250 mm
WHEAT_IRR = config.FIELDS["dlg-ww-02-irr"]  # irrigated winter wheat, 9.5 t/ha
ENGINE_DIR = Path(fusion.__file__).resolve().parent


# ================================================================================================
# Synthetic data helpers (also used by tests/test_api.py)
# ================================================================================================
def make_daily(start: date, end: date, *, precip: float = 1.0, tmean: float = 12.0, sm: float = 0.25) -> pd.DataFrame:
    """Contract-shaped daily weather frame with constant values."""
    idx = pd.date_range(start, end, freq="D", name="date")
    n = len(idx)
    return pd.DataFrame({
        "tmin": np.full(n, tmean - 4.0), "tmax": np.full(n, tmean + 4.0), "tmean": np.full(n, tmean),
        "precip": np.full(n, precip), "rh_mean": np.full(n, 70.0), "et0": np.full(n, 3.0),
        "sm_0_7": np.full(n, sm), "sm_7_28": np.full(n, sm), "sm_28_100": np.full(n, sm),
        "leaf_wet_hours": np.full(n, 4.0), "wind_mean": np.full(n, 3.0),
    }, index=idx)


def make_hourly(start: date, end: date, *, temp: float = 12.0, rh: float = 80.0) -> pd.DataFrame:
    """Contract-shaped hourly weather frame from ``start`` 00:00 to ``end`` 23:00."""
    idx = pd.date_range(pd.Timestamp(start), pd.Timestamp(end) + pd.Timedelta(hours=23), freq="h", name="time")
    n = len(idx)
    return pd.DataFrame({
        "temp": np.full(n, temp), "rh": np.full(n, rh), "precip": np.zeros(n), "dewpoint": np.full(n, temp - 2),
        "wind": np.full(n, 2.0), "leaf_wet": (np.full(n, rh) >= 90).astype(float), "sm_0_7": np.full(n, 0.25),
    }, index=idx)


def gstage(zadoks: int, on: date = date(2024, 5, 20)) -> GrowthStage:
    return GrowthStage(date=on, zadoks=zadoks, label_key=fusion.gs_label_key(zadoks), gdd_since_sowing=1000.0)


def drought(cdi: str = "normal", *, on: date = date(2024, 5, 20), sm_pct: float | None = 50.0,
            deficit: float | None = 40.0, spi: float | None = 0.0) -> DroughtStatus:
    return DroughtStatus(date=on, cdi_class=cdi, spi_1=spi, spi_3=spi, soil_moisture_percentile=sm_pct,
                         water_deficit_mm=deficit,
                         drivers=[Driver(key="driver.spi_3", value=spi or 0.0, source="agroduet-indicators")])


def risk(disease: str, score: float, *, on: date = date(2024, 5, 20), fc: list[float] | None = None) -> DiseaseRisk:
    return DiseaseRisk(disease=disease, date=on, score=score, level=fusion.level_for_score(score),
                       forecast_scores=fc or [], infection_events_14d=1,
                       drivers=[Driver(key="driver.leaf_wetness_hours", value=12.0, unit="h", weight=score)])


@dataclass
class FakeWorld:
    """Synthetic B1/B2 outputs; records what the engine passed to the providers."""

    gs: GrowthStage = dc_field(default_factory=lambda: gstage(37))
    drought: DroughtStatus = dc_field(default_factory=drought)
    drought_limitations: list[str] = dc_field(default_factory=lambda: ["limitation.reanalysis_not_insitu"])
    drought_details: dict[str, Any] = dc_field(default_factory=dict)
    risks: list[DiseaseRisk] = dc_field(default_factory=list)
    topsoil_pct: float | None = None
    disease_error: bool = False
    irrigation_plan: Any = None          # fusion.IrrigationPlan returned by the patched assumed_irrigation
    calls: dict[str, Any] = dc_field(default_factory=dict)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> FakeWorld:
    w = FakeWorld()

    def fake_gs(field, on, daily):
        w.calls["gs_daily_max"] = pd.DatetimeIndex(daily.index).max()
        return w.gs.model_copy(update={"date": on})

    def fake_drought(field, on, daily_hist, daily_fc, ndvi, **kwargs):
        w.calls["drought_irrigation_mm"] = kwargs.get("irrigation_mm")
        w.calls["drought_hist_max"] = pd.DatetimeIndex(daily_hist.index).max()
        w.calls["drought_fc"] = None if daily_fc is None else (pd.DatetimeIndex(daily_fc.index).min(),
                                                               pd.DatetimeIndex(daily_fc.index).max())
        return fusion.DroughtResult(status=w.drought.model_copy(update={"date": on}),
                                    limitations=list(w.drought_limitations), details=dict(w.drought_details))

    def fake_risks(field, on, hourly_hist, daily_hist, hourly_fc):
        w.calls["hourly_hist_max"] = pd.DatetimeIndex(hourly_hist.index).max()
        w.calls["hourly_fc"] = None if hourly_fc is None else (pd.DatetimeIndex(hourly_fc.index).min(),
                                                               pd.DatetimeIndex(hourly_fc.index).max())
        if w.disease_error:
            raise ValueError("no hourly weather within the 7 days before on")
        return [r.model_copy(update={"date": on}) for r in w.risks]

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a network loader was called although data were supplied")

    for var in ("AGRODUET_M4_TEMPLATE", "AGRODUET_M1_TEMPLATE", "AGRODUET_RISKCARD_EO"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(fusion, "compute_growth_stage", fake_gs)
    monkeypatch.setattr(fusion, "compute_drought", fake_drought)
    monkeypatch.setattr(fusion, "compute_disease_risks", fake_risks)
    monkeypatch.setattr(fusion, "topsoil_moisture_percentile", lambda daily, on: w.topsoil_pct)
    monkeypatch.setattr(fusion, "assumed_irrigation", lambda field, on, daily: w.irrigation_plan)
    monkeypatch.setattr(fusion, "load_ndvi", lambda field, on: None)
    monkeypatch.setattr(fusion, "weather_source", lambda data=None: fusion.WEATHER_SOURCE_FALLBACK)
    for name in ("load_daily", "load_hourly", "load_forecast_daily", "load_forecast_hourly"):
        monkeypatch.setattr(fusion, name, forbidden)
    monkeypatch.setattr(fusion, "today", lambda *_a, **_k: TODAY)
    return w


def replay_card(w: FakeWorld, field=WHEAT, on: date = date(2024, 5, 20), **kwargs: Any) -> RiskCard:
    """Risk card for a replay date with 60 days of history and 7 observed days afterwards."""
    precip = kwargs.pop("precip", 1.0)
    tmean = kwargs.pop("tmean", 12.0)
    daily = make_daily(on - timedelta(days=60), on + timedelta(days=7), precip=precip, tmean=tmean)
    hourly = make_hourly(on - timedelta(days=30), on + timedelta(days=3))
    return fusion.build_risk_card(field, on, daily_hist=daily, hourly_hist=hourly, **kwargs)


def emitted_keys(card: RiskCard) -> set[str]:
    keys: set[str] = set()
    for rec in card.recommendations:
        e = rec.explanation
        keys.add(e.summary_key)
        keys.update(e.limitations)
        keys.update(d.key for d in e.drivers)
        keys.update(v for v in e.params.values() if isinstance(v, str) and explain.has_key(v))
    keys.add(card.growth_stage.label_key)
    keys.add(f"drought.{card.drought.cdi_class}")
    keys.update(f"disease.{d.disease}" for d in card.diseases)
    return keys


# ================================================================================================
# Drought -> attainable yield
# ================================================================================================
class TestYieldPotential:
    def test_normal_season_keeps_expected_yield(self) -> None:
        assert fusion.yield_potential(WHEAT, drought("normal"), gstage(65)) == pytest.approx(9.0)

    def test_alert_at_flowering_uses_full_class_penalty(self) -> None:
        # stage weight at flowering = 1 (FAO-33 Ky ratio), alert penalty 0.30 (heuristic)
        assert fusion.drought_stage_weight(65) == pytest.approx(1.0)
        assert fusion.yield_potential(WHEAT, drought("alert"), gstage(65)) == pytest.approx(9.0 * 0.70)

    def test_vegetative_stage_is_less_sensitive(self) -> None:
        # Ky vegetative / Ky flowering = 0.2 / 0.6
        assert fusion.drought_stage_weight(32) == pytest.approx(1 / 3)
        assert fusion.yield_potential(WHEAT, drought("alert"), gstage(32)) == pytest.approx(9.0 * (1 - 0.30 / 3), abs=1e-3)

    def test_severity_is_monotonic(self) -> None:
        y = [fusion.yield_potential(WHEAT, drought(c), gstage(60)) for c in ("normal", "watch", "warning", "alert")]
        assert y == sorted(y, reverse=True) and y[0] > y[-1]

    def test_irrigated_field_has_no_drought_penalty(self) -> None:
        assert fusion.yield_potential(WHEAT_IRR, drought("alert"), gstage(65)) == pytest.approx(9.5)

    def test_ripening_insensitive_and_unknown_class_rejected(self) -> None:
        assert fusion.drought_yield_factor("alert", 92) == pytest.approx(1.0)
        with pytest.raises(ValueError):
            fusion.drought_yield_factor("severe", 60)


# ================================================================================================
# Economic threshold
# ================================================================================================
class TestEconomics:
    def test_formula_matches_documentation(self) -> None:
        r = risk("septoria_tritici", 0.8)
        econ = fusion.economic_assessment(WHEAT, r, gstage(45), 9.0)
        loss = 9.0 * fusion.MAX_LOSS_FRACTION["septoria_tritici"] * 0.8 ** 2 * fusion.stage_sensitivity(45)
        avoidable = loss * config.FUNGICIDE_EFFICACY * config.PRICE_EUR_T["winter_wheat"]
        cost = config.FUNGICIDE_COST_EUR_HA + config.APPLICATION_COST_EUR_HA
        assert econ.expected_loss_t_ha == pytest.approx(loss, abs=1e-3)
        assert econ.avoidable_loss_eur_ha == pytest.approx(avoidable, abs=0.01)
        assert econ.treatment_cost_eur_ha == pytest.approx(cost)
        assert econ.net_benefit_eur_ha == pytest.approx(avoidable - cost, abs=0.01)
        assert econ.decision == "treat"

    def test_high_risk_alert_drought_lowers_net_benefit(self) -> None:
        r, gs = risk("septoria_tritici", 0.85), gstage(65)
        normal = fusion.economic_assessment(WHEAT, r, gs, fusion.yield_potential(WHEAT, drought("normal"), gs))
        alert = fusion.economic_assessment(WHEAT, r, gs, fusion.yield_potential(WHEAT, drought("alert"), gs))
        assert alert.yield_potential_t_ha < normal.yield_potential_t_ha
        assert alert.net_benefit_eur_ha < normal.net_benefit_eur_ha
        assert alert.avoidable_loss_eur_ha == pytest.approx(0.7 * normal.avoidable_loss_eur_ha, abs=0.02)

    def test_drought_can_flip_the_decision(self) -> None:
        # the cross-domain effect: same disease risk, treatment pays off only without drought
        r, gs = risk("septoria_tritici", 0.5), gstage(65)
        normal = fusion.economic_assessment(WHEAT, r, gs, fusion.yield_potential(WHEAT, drought("normal"), gs))
        alert = fusion.economic_assessment(WHEAT, r, gs, fusion.yield_potential(WHEAT, drought("alert"), gs))
        assert normal.decision == "treat"
        assert alert.decision in ("borderline", "do_not_treat")

    @pytest.mark.parametrize("net,expected", [(10.01, "treat"), (10.0, "borderline"), (0.0, "borderline"),
                                              (-10.0, "borderline"), (-10.01, "do_not_treat")])
    def test_decision_band(self, net: float, expected: str) -> None:
        assert fusion.decide(net) == expected

    def test_zero_risk_costs_the_treatment(self) -> None:
        econ = fusion.economic_assessment(WHEAT, risk("yellow_rust", 0.0), gstage(39), 9.0)
        assert econ.expected_loss_t_ha == 0.0
        assert econ.net_benefit_eur_ha == pytest.approx(-(config.FUNGICIDE_COST_EUR_HA + config.APPLICATION_COST_EUR_HA))
        assert econ.decision == "do_not_treat"

    def test_price_and_cost_overrides(self) -> None:
        r, gs = risk("brown_rust", 0.7), gstage(55)
        cheap = fusion.economic_assessment(WHEAT, r, gs, 9.0, 150.0, treatment_cost_eur_ha=80.0)
        dear = fusion.economic_assessment(WHEAT, r, gs, 9.0, 300.0, treatment_cost_eur_ha=30.0)
        assert cheap.price_eur_t == 150.0 and cheap.treatment_cost_eur_ha == 80.0
        assert dear.net_benefit_eur_ha > cheap.net_benefit_eur_ha
        with pytest.raises(ValueError):
            fusion.economic_assessment(WHEAT, r, gs, 9.0, efficacy=1.5)

    def test_stage_sensitivity_shapes(self) -> None:
        assert fusion.stage_sensitivity(50, "fusarium_head_blight") == 0.0       # no ears yet
        assert fusion.stage_sensitivity(65, "fusarium_head_blight") == 1.0       # flowering
        assert fusion.stage_sensitivity(80, "fusarium_head_blight") == 0.0
        assert fusion.stage_sensitivity(45, "septoria_tritici") == 1.0           # top leaves emerged
        assert fusion.stage_sensitivity(15) < fusion.stage_sensitivity(31) < fusion.stage_sensitivity(37)
        assert fusion.stage_sensitivity(90) == 0.0

    def test_loss_parameters_are_bounded_by_cited_sources(self) -> None:
        assert set(fusion.LOSS_REFERENCES) == set(fusion.DISEASE_IDS)
        for disease, ref in fusion.LOSS_REFERENCES.items():
            assert 0 < fusion.MAX_LOSS_FRACTION[disease] <= ref.reported_upper_loss
            assert ref.url.startswith("https://") and ref.citation
        assert fusion.damage_fraction(0.5) == pytest.approx(0.25)


# ================================================================================================
# NOSTRADAMUS overrides
# ================================================================================================
class TestOverrides:
    def test_m4_scores_override_rules(self) -> None:
        on = date(2024, 5, 20)
        rules = [risk("septoria_tritici", 0.2, fc=[0.3]), risk("yellow_rust", 0.1)]
        out, rule_scores = fusion.apply_m4_scores(rules, {"septoria_tritici": 0.9, "net_blotch": 1.7,
                                                          "tan_spot": 0.5, "yellow_rust": float("nan")}, on)
        by = {r.disease: r for r in out}
        assert by["septoria_tritici"].score == 0.9 and by["septoria_tritici"].source == "nostradamus-m4"
        assert by["septoria_tritici"].level == "high"
        assert by["septoria_tritici"].forecast_scores == [0.3]                   # stays rule-based
        assert {d.key for d in by["septoria_tritici"].drivers} >= {"driver.m4_score", "driver.rule_score"}
        # regression (review 2026-11-30): the rule drivers stay as information with weight 0, so the
        # driver weights sum to the shown (M4) score instead of M4 + rule score
        assert sum(d.weight for d in by["septoria_tritici"].drivers) == pytest.approx(by["septoria_tritici"].score)
        assert all(d.weight == 0.0 for d in by["septoria_tritici"].drivers if d.source == "agroduet-rules")
        assert by["yellow_rust"].source == "agroduet-rules"                     # NaN ignored
        assert by["net_blotch"].score == 1.0 and by["net_blotch"].source == "nostradamus-m4"  # clamped, added
        assert "tan_spot" not in by                                             # not a contract disease id
        assert rule_scores == {"septoria_tritici": 0.2}

    def test_m1_class_overrides_indicator_class(self) -> None:
        status, indicator = fusion.apply_m1_class(drought("normal"), "alert")
        assert status.cdi_class == "alert" and status.source == "nostradamus-m1" and indicator == "normal"
        same, none = fusion.apply_m1_class(drought("watch"), None)
        assert same.cdi_class == "watch" and none is None
        with pytest.raises(ValueError):
            fusion.apply_m1_class(drought("normal"), "catastrophic")

    def test_class_agreement(self) -> None:
        assert fusion.class_agreement("alert", "alert") == 1.0
        assert fusion.class_agreement("alert", "warning") == 0.7
        assert fusion.class_agreement("alert", "normal") == 0.4
        assert fusion.class_agreement(None, "alert") == fusion.SINGLE_SOURCE_AGREEMENT


# ================================================================================================
# Risk card (B1/B2 replaced by FakeWorld)
# ================================================================================================
class TestRiskCard:
    def test_replay_uses_history_up_to_date_and_observed_proxy_forecast(self, world: FakeWorld) -> None:
        on = date(2024, 5, 20)
        world.risks = [risk("septoria_tritici", 0.3)]
        card = replay_card(world, on=on)
        assert card.mode == "replay" and card.date == on
        assert world.calls["gs_daily_max"] == pd.Timestamp(on)
        assert world.calls["drought_hist_max"] == pd.Timestamp(on)
        assert world.calls["drought_fc"] == (pd.Timestamp(on + timedelta(days=1)), pd.Timestamp(on + timedelta(days=7)))
        assert world.calls["hourly_hist_max"] == pd.Timestamp(on) + pd.Timedelta(hours=23)
        assert world.calls["hourly_fc"] == (pd.Timestamp(on + timedelta(days=1)),
                                            pd.Timestamp(on + timedelta(days=3)) + pd.Timedelta(hours=23))
        for rec in card.recommendations:
            assert "limit.replay_perfect_forecast" in rec.explanation.limitations
        assert card.offline_valid_until - card.generated_at == fusion.REPLAY_CARD_VALIDITY

    def test_replay_before_2021_keeps_reference_period_but_stays_causal(self, world: FakeWorld,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
        on = date(2018, 6, 20)
        world.risks = [risk("septoria_tritici", 0.3)]
        seen: dict[str, Any] = {}

        def fake_drought(field, on_, daily_hist, daily_fc, ndvi):
            seen["hist_max"] = pd.DatetimeIndex(daily_hist.index).max()
            seen["ndvi_max"] = None if ndvi is None else pd.DatetimeIndex(ndvi.index).max()
            return fusion.DroughtResult(status=world.drought.model_copy(update={"date": on_}))

        daily = make_daily(on - timedelta(days=60), date(2021, 3, 1))
        hourly = make_hourly(on - timedelta(days=30), on + timedelta(days=3))
        ndvi = _ndvi_frame(date(2018, 1, 1), date(2019, 6, 1))
        monkeypatch.setattr(fusion, "compute_drought", fake_drought)
        card = fusion.build_risk_card(WHEAT, on, daily_hist=daily, hourly_hist=hourly, ndvi=ndvi)
        assert seen["hist_max"] == pd.Timestamp(fusion.REFERENCE_PERIOD_END)   # whole 1991-2020 period
        assert world.calls["gs_daily_max"] == pd.Timestamp(on)                 # stage, disease: up to `on`
        assert seen["ndvi_max"] <= pd.Timestamp(on)                            # no later scenes
        for rec in card.recommendations:
            assert "limit.replay_reference_period" in rec.explanation.limitations
            assert "limit.phenology_not_validated_site" not in rec.explanation.limitations   # DLG calibrated
        later = replay_card(world, on=date(2024, 5, 20))
        assert not any("limit.replay_reference_period" in r.explanation.limitations for r in later.recommendations)
        cyprus = replay_card(world, field=config.FIELDS["ach-wb-01"], on=date(2025, 2, 20))
        assert all("limit.phenology_not_validated_site" in r.explanation.limitations for r in cyprus.recommendations)

    def test_card_is_schema_valid_and_rendered(self, world: FakeWorld) -> None:
        world.risks = [risk("septoria_tritici", 0.9), risk("brown_rust", 0.1)]
        card = replay_card(world)
        again = RiskCard.model_validate(json.loads(card.model_dump_json()))
        assert again == card
        assert card.recommendations, "a card always carries at least one recommendation"
        for rec in card.recommendations:
            assert rec.explanation.text and "{" not in rec.explanation.text
            assert 0.0 <= rec.confidence <= 1.0
            assert set(rec.explanation.data_sources) <= {s.id for s in card.data_sources}
        assert {"open-meteo-era5", "agroduet-gdd", "agroduet-rules", "agroduet-economics"} <= {s.id for s in card.data_sources}

    def test_high_risk_gives_fungicide_recommendation(self, world: FakeWorld) -> None:
        world.risks = [risk("septoria_tritici", 0.9), risk("brown_rust", 0.1)]
        card = replay_card(world)
        top = card.recommendations[0]
        assert top.kind == "fungicide" and top.priority == 1 and top.target == "septoria_tritici"
        assert top.economic is not None and top.economic.decision == "treat"
        assert top.window_end == date(2024, 5, 20) + timedelta(days=fusion.FUNGICIDE_WINDOW_DAYS)
        keys = {d.key for d in top.explanation.drivers}
        assert {"driver.net_benefit", "driver.yield_potential", "driver.drought_yield_factor",
                "driver.leaf_wetness_hours"} <= keys
        assert "limit.rules_baseline" in top.explanation.limitations
        assert not any(r.kind == "no_fungicide" for r in card.recommendations)
        assert card.overall_level == "high"

    def test_alert_drought_lowers_net_benefit_in_card(self, world: FakeWorld) -> None:
        world.gs = gstage(65)
        world.risks = [risk("septoria_tritici", 0.85)]
        normal = replay_card(world)
        world.drought = drought("alert")
        alert = replay_card(world)
        e_n = next(r.economic for r in normal.recommendations if r.economic)
        e_a = next(r.economic for r in alert.recommendations if r.economic)
        assert e_a.net_benefit_eur_ha < e_n.net_benefit_eur_ha
        assert e_a.yield_potential_t_ha == pytest.approx(0.7 * e_n.yield_potential_t_ha, abs=1e-3)

    def test_borderline_becomes_scouting(self, world: FakeWorld, monkeypatch: pytest.MonkeyPatch) -> None:
        world.risks = [risk("yellow_rust", 0.5)]
        # pick the price so that the net benefit lands inside the +-10 EUR/ha band
        econ = fusion.economic_assessment(WHEAT, world.risks[0], world.gs, 9.0, 100.0)
        cost = econ.avoidable_loss_eur_ha  # net = 0 -> borderline
        card = replay_card(world, price_eur_t=100.0, treatment_cost_eur_ha=cost)
        rec = card.recommendations[0]
        assert rec.kind == "scouting" and rec.explanation.summary_key == "rec.scouting_borderline"
        assert rec.economic is not None and rec.economic.decision == "borderline"
        assert not any(r.kind in ("fungicide", "no_fungicide") for r in card.recommendations)

    def test_low_risk_gives_single_no_fungicide(self, world: FakeWorld) -> None:
        world.risks = [risk("septoria_tritici", 0.05), risk("brown_rust", 0.2), risk("yellow_rust", 0.1)]
        card = replay_card(world)
        nofun = [r for r in card.recommendations if r.kind == "no_fungicide"]
        assert len(nofun) == 1 and nofun[0].target == "brown_rust"   # closest to the threshold
        assert nofun[0].economic.decision == "do_not_treat"

    def test_forecast_rise_prompts_scouting(self, world: FakeWorld) -> None:
        world.risks = [risk("brown_rust", 0.2, fc=[0.5, 0.9, 0.95])]
        card = replay_card(world)
        rec = next(r for r in card.recommendations if r.explanation.summary_key == "rec.scouting_forecast")
        assert rec.kind == "scouting" and rec.priority == 2 and rec.target == "brown_rust"
        assert rec.explanation.params["forecast_pct"] == 95 and rec.explanation.params["net_fc"] > 10

    def test_m4_override_and_disagreement_reduce_confidence(self, world: FakeWorld) -> None:
        world.risks = [risk("septoria_tritici", 0.1), risk("brown_rust", 0.1)]
        card = replay_card(world, m4_scores={"septoria_tritici": 0.9, "brown_rust": 0.15})
        sept = next(d for d in card.diseases if d.disease == "septoria_tritici")
        assert sept.source == "nostradamus-m4" and sept.score == 0.9
        rec = next(r for r in card.recommendations if r.target == "septoria_tritici")
        assert rec.kind == "fungicide"
        assert "limit.m4_rules_disagreement" in rec.explanation.limitations
        assert rec.confidence == pytest.approx(1.0 * (1 - 0.8), abs=0.01)   # complete data x agreement 0.2
        assert "nostradamus-m4-disease-risk" in {s.id for s in card.data_sources}

    def test_m1_class_overrides_indicators_in_card(self, world: FakeWorld) -> None:
        world.gs = gstage(65)
        world.risks = [risk("septoria_tritici", 0.3)]
        card = replay_card(world, m1_cdi_class="alert")
        assert card.drought.cdi_class == "alert" and card.drought.source == "nostradamus-m1"
        rec = next(r for r in card.recommendations if r.economic is not None)
        assert rec.economic.yield_potential_t_ha == pytest.approx(9.0 * 0.7)
        assert "limit.m1_indicator_disagreement" in rec.explanation.limitations
        assert "limit.indicators_baseline" not in rec.explanation.limitations
        assert "nostradamus-m1-cdi" in {s.id for s in card.data_sources}

    def test_irrigation_trigger(self, world: FakeWorld) -> None:
        world.gs = gstage(45)
        world.drought = drought("warning", deficit=120.0)
        world.drought_details = {"water_balance": {"taw_mm": 200.0, "raw_mm": 110.0}}
        card = replay_card(world, field=WHEAT_IRR, precip=0.5)   # 3-day forecast rain = 1.5 mm
        rec = next(r for r in card.recommendations if r.kind == "irrigation")
        # need 120 - 0.2 * 200 = 80 mm (refill to 80 % TAW); one application is capped at 30 mm
        assert rec.amount == fusion.IRRIGATION_MAX_APPLICATION_MM == 30.0
        assert rec.explanation.params["total"] == 80.0
        assert any(d.key == "driver.irrigation_need_total" and d.value == 80.0 for d in rec.explanation.drivers)
        assert "80 mm" in rec.explanation.text and "30 mm" in rec.explanation.text
        assert rec.priority == 1 and rec.target == "root_zone"
        assert rec.explanation.summary_key == "rec.irrigation"
        assert rec.explanation.params["rain_3d"] == pytest.approx(1.5)
        assert "limit.irrigation_rule_heuristic" in rec.explanation.limitations
        assert "limit.water_balance_fallback" not in rec.explanation.limitations
        # the irrigated plot keeps its full attainable yield (assumption made explicit)
        assert card.growth_stage.zadoks == 45

    def test_irrigation_amount_rounded_to_5_mm_and_fallback(self, world: FakeWorld) -> None:
        world.gs = gstage(45)
        world.drought = drought("warning", deficit=150.0)   # no water-balance details -> FAO-56 fallback
        card = replay_card(world, field=WHEAT_IRR, precip=0.0)
        rec = next(r for r in card.recommendations if r.kind == "irrigation")
        # TAW = 250 mm (field capacity), RAW = 0.55 * 250 = 137.5; need = 150 - 50 = 100, capped at 30
        assert rec.explanation.params["total"] == 100.0 and rec.amount == 30.0 and rec.amount % 5 == 0
        assert "limit.water_balance_fallback" in rec.explanation.limitations

    @pytest.mark.parametrize("case", ["rain", "rainfed", "below_raw", "dormant"])
    def test_no_irrigation_advice(self, world: FakeWorld, case: str) -> None:
        world.gs = gstage(45)
        world.drought = drought("warning", deficit=120.0)
        world.drought_details = {"water_balance": {"taw_mm": 200.0, "raw_mm": 110.0}}
        kwargs: dict[str, Any] = {"field": WHEAT_IRR, "precip": 0.5}
        if case == "rain":
            kwargs["precip"] = 4.0                              # 12 mm in 3 days >= 10 mm
        elif case == "rainfed":
            kwargs["field"] = WHEAT
        elif case == "below_raw":
            world.drought = drought("warning", deficit=100.0)   # 100 <= RAW 110
        elif case == "dormant":
            kwargs["tmean"] = 2.0
        card = replay_card(world, **kwargs)
        assert not any(r.kind == "irrigation" for r in card.recommendations)

    def test_no_repeated_irrigation_advice_while_a_window_is_open(self, world: FakeWorld) -> None:
        """Regression (review 2026-11-30): the same ~155 mm advice used to be repeated every day. With
        an earlier (assumed) advice younger than the minimum interval only a reminder is shown."""
        world.gs = gstage(45)
        world.drought = drought("warning", deficit=150.0)
        world.drought_details = {"water_balance": {"taw_mm": 250.0, "raw_mm": 137.5, "ks": 0.9}}
        on = date(2024, 5, 20)
        world.irrigation_plan = fusion.IrrigationPlan(
            applications=pd.Series({pd.Timestamp(on): 30.0}), logged=False,
            last_advice=on - timedelta(days=1), last_amount=30.0)
        card = replay_card(world, field=WHEAT_IRR, on=on, precip=0.0)
        irr = [r for r in card.recommendations if r.kind == "irrigation"]
        assert len(irr) == 1 and irr[0].priority == 3 and irr[0].amount is None
        assert irr[0].explanation.summary_key == "rec.irrigation_in_progress"
        assert irr[0].window_start == on - timedelta(days=1) and irr[0].window_end == on + timedelta(days=1)
        assert "limit.irrigation_assumed_applied" in irr[0].explanation.limitations
        assert world.calls["drought_irrigation_mm"] is world.irrigation_plan.applications
        # three days after the last advice the window is closed: a new (capped) advice is allowed
        world.irrigation_plan = fusion.IrrigationPlan(
            applications=pd.Series({pd.Timestamp(on - timedelta(days=2)): 30.0}), logged=False,
            last_advice=on - timedelta(days=3), last_amount=30.0)
        card = replay_card(world, field=WHEAT_IRR, on=on, precip=0.0)
        irr = [r for r in card.recommendations if r.kind == "irrigation"]
        assert len(irr) == 1 and irr[0].priority == 1 and irr[0].amount == 30.0

    def test_irrigated_yield_factor_follows_the_modelled_water_status(self, world: FakeWorld) -> None:
        """No drought penalty only while the modelled root zone of the irrigated plot is not stressed."""
        assert fusion.drought_yield_factor("warning", 65, irrigated=True, water_stressed=False) == 1.0
        assert fusion.drought_yield_factor("warning", 65, irrigated=True, water_stressed=True) == \
            pytest.approx(fusion.drought_yield_factor("warning", 65))
        world.gs = gstage(65)
        world.risks = [risk("septoria_tritici", 0.5)]
        for ks, stressed in ((1.0, False), (0.38, True)):
            world.drought = drought("warning", deficit=200.0 if stressed else 100.0)
            world.drought_details = {"water_balance": {"taw_mm": 250.0, "raw_mm": 137.5, "ks": ks}}
            card = replay_card(world, field=WHEAT_IRR)
            rec = next(r for r in card.recommendations if r.economic is not None)
            lims = rec.explanation.limitations
            if stressed:
                assert rec.economic.yield_potential_t_ha < WHEAT_IRR.expected_yield_t_ha
                assert "limit.irrigated_water_stress" in lims and "limit.irrigated_no_drought_penalty" not in lims
            else:
                assert rec.economic.yield_potential_t_ha == pytest.approx(WHEAT_IRR.expected_yield_t_ha)
                assert "limit.irrigated_no_drought_penalty" in lims

    @pytest.mark.parametrize("supplied,expected", [
        ({}, ["limit.economics_defaults"]),
        ({"price_eur_t": 300, "treatment_cost_eur_ha": 40}, ["limit.economics_default_efficacy"]),
        ({"efficacy": 0.6}, ["limit.economics_default_price", "limit.economics_default_cost"]),
        ({"price_eur_t": 300, "treatment_cost_eur_ha": 40, "efficacy": 0.6}, []),
    ])
    def test_economics_caveat_names_only_the_defaulted_parameters(self, world: FakeWorld, supplied: dict[str, Any],
                                                                  expected: list[str]) -> None:
        """Regression (review 2026-11-30): a user who set price and cost in the PWA was still told that
        price, cost and efficacy were all defaults."""
        world.gs = gstage(45)
        world.risks = [risk("septoria_tritici", 0.8)]
        card = replay_card(world, **supplied)
        rec = next(r for r in card.recommendations if r.economic is not None)
        got = [k for k in rec.explanation.limitations if k.startswith("limit.economics_default")]
        assert got == expected
        assert "limit.expected_yield_assumption" in rec.explanation.limitations

    def test_nitrogen_delay_when_topsoil_dry_and_no_rain(self, world: FakeWorld) -> None:
        world.gs = gstage(32)
        world.topsoil_pct = 12.0
        card = replay_card(world, precip=0.2)    # 1 mm in 5 days
        rec = next(r for r in card.recommendations if r.kind == "nitrogen_timing")
        assert rec.explanation.summary_key == "rec.nitrogen_delay" and rec.priority == 2
        assert rec.explanation.params["sm_pct"] == 12.0 and rec.explanation.params["rain_5d"] == pytest.approx(1.0)
        assert "driver.topsoil_moisture_percentile" in {d.key for d in rec.explanation.drivers}

    def test_nitrogen_falls_back_to_root_zone_percentile(self, world: FakeWorld) -> None:
        world.gs = gstage(35)
        world.drought = drought("watch", sm_pct=15.0)
        card = replay_card(world, precip=0.0)
        rec = next(r for r in card.recommendations if r.kind == "nitrogen_timing")
        assert "limit.topsoil_proxy_root_zone" in rec.explanation.limitations

    @pytest.mark.parametrize("zadoks,precip,topsoil", [(32, 2.0, 12.0), (45, 0.2, 12.0), (32, 0.2, 35.0)])
    def test_no_nitrogen_delay(self, world: FakeWorld, zadoks: int, precip: float, topsoil: float) -> None:
        world.gs = gstage(zadoks)
        world.topsoil_pct = topsoil
        card = replay_card(world, precip=precip)
        assert not any(r.kind == "nitrogen_timing" for r in card.recommendations)

    def test_drought_scouting_prompt(self, world: FakeWorld) -> None:
        world.gs = gstage(55)
        world.drought = drought("alert")
        card = replay_card(world)
        rec = next(r for r in card.recommendations if r.target == "drought")
        assert rec.kind == "scouting" and rec.explanation.summary_key == "rec.scouting_drought"
        assert card.overall_level == "high"

    def test_drought_level_follows_drought_advice_window(self, world: FakeWorld) -> None:
        assert fusion.drought_overall_level("warning", 55) == "high"
        assert fusion.drought_overall_level("watch", 30) == "moderate"
        assert fusion.drought_overall_level("warning", 11) == "moderate"   # seedling / winter dormancy
        assert fusion.drought_overall_level("watch", 11) == "low"
        assert fusion.drought_overall_level("alert", 92) == "moderate"     # ripening
        assert fusion.drought_overall_level("normal", 55) == "low"
        assert fusion.drought_overall_level("warning", 30, t7=-0.4) == "moderate"   # frost: crop dormant
        assert fusion.drought_overall_level("warning", 30, t7=None) == "high"       # temperature unknown
        world.gs = gstage(11)
        world.drought = drought("warning")
        world.risks = [risk("septoria_tritici", 0.05)]
        card = replay_card(world)
        assert card.drought.cdi_class == "warning"                        # class itself unchanged
        assert card.overall_level == "moderate"
        assert not any(r.target == "drought" for r in card.recommendations)

    def test_no_drought_scouting_while_crop_is_cold(self, world: FakeWorld) -> None:
        world.gs = gstage(23)
        world.drought = drought("warning")
        cold = replay_card(world, tmean=1.0)
        assert not any(r.target == "drought" for r in cold.recommendations) and cold.overall_level != "high"
        mild = replay_card(world, tmean=9.0)
        assert any(r.target == "drought" for r in mild.recommendations) and mild.overall_level == "high"

    def test_disease_failure_degrades_to_scouting(self, world: FakeWorld) -> None:
        world.disease_error = True
        card = replay_card(world)
        assert card.diseases == []
        rec = next(r for r in card.recommendations if r.explanation.summary_key == "rec.scouting_no_data")
        assert "limit.no_hourly_weather" in rec.explanation.limitations

    def test_no_action_for_crop_without_disease_rules(self, world: FakeWorld) -> None:
        maize = WHEAT.model_copy(update={"id": "maize-test", "crop": "grain_maize"})
        card = replay_card(world, field=maize)
        assert [r.kind for r in card.recommendations] == ["no_action"]

    def test_no_crop_stage_gives_only_the_no_crop_note(self, world: FakeWorld) -> None:
        """D3: between the assumed harvest and the next sowing no fungicide, irrigation, nitrogen or drought
        advice is derived for a crop that is not on the field; the card says so and names the next sowing."""
        on = date(2024, 8, 20)
        world.gs = fusion.no_crop_stage(on)
        world.risks = [risk("septoria_tritici", 0.9, on=on)]
        world.drought = drought("alert", on=on, deficit=180.0)
        world.topsoil_pct = 5.0
        for field in (WHEAT, WHEAT_IRR):
            card = replay_card(world, field=field, on=on, precip=0.0, tmean=15.0)
            assert (card.growth_stage.zadoks, card.growth_stage.label_key) == (0, "gs.no_crop")
            assert [(r.kind, r.explanation.summary_key) for r in card.recommendations] == [("no_action", "rec.no_crop")]
            rec = card.recommendations[0]
            assert rec.economic is None and rec.priority == 3
            assert rec.explanation.params["sowing"] == "2024-10-08" == fusion.next_sowing_date(field, on).isoformat()
            assert rec.explanation.params["days"] == fusion.POST_RIPE_DAYS
            assert "limit.harvest_assumed" in rec.explanation.limitations
            assert "2024-10-08" in rec.explanation.text and "No crop on the field" in rec.explanation.text
        assert fusion.next_sowing_date(WHEAT, date(2024, 10, 7)) == date(2024, 10, 8)
        assert fusion.next_sowing_date(WHEAT, date(2024, 10, 8)) == date(2025, 10, 8)

    def test_live_mode_uses_supplied_forecast(self, world: FakeWorld) -> None:
        daily = make_daily(TODAY - timedelta(days=60), TODAY)
        hourly = make_hourly(TODAY - timedelta(days=30), TODAY)
        fc_d = make_daily(TODAY, TODAY + timedelta(days=7))           # forecast starts today (B1 behaviour)
        fc_h = make_hourly(TODAY, TODAY + timedelta(days=3))
        world.risks = [risk("septoria_tritici", 0.2)]
        card = fusion.build_risk_card(WHEAT, TODAY, daily_hist=daily, hourly_hist=hourly, daily_fc=fc_d,
                                      hourly_fc=fc_h, lang="lt")
        assert card.mode == "live"
        assert world.calls["drought_fc"][0] == pd.Timestamp(TODAY + timedelta(days=1))   # today's row dropped
        assert all("limit.replay_perfect_forecast" not in r.explanation.limitations for r in card.recommendations)
        assert card.offline_valid_until - card.generated_at == fusion.LIVE_CARD_VALIDITY
        assert "€/ha" in card.recommendations[0].explanation.text

    def test_loaders_called_with_expected_ranges(self, world: FakeWorld, monkeypatch: pytest.MonkeyPatch) -> None:
        on = date(2024, 5, 20)
        requested: dict[str, tuple] = {}

        def fake_daily(lat, lon, start, end):
            requested["daily"] = (lat, lon, start, end)
            return make_daily(on - timedelta(days=40), end)

        def fake_hourly(lat, lon, start, end):
            requested["hourly"] = (start, end)
            return make_hourly(start, end)

        monkeypatch.setattr(fusion, "load_daily", fake_daily)
        monkeypatch.setattr(fusion, "load_hourly", fake_hourly)
        card = fusion.build_risk_card(WHEAT, on)
        site = config.SITES["dlg-bernburg"]
        assert requested["daily"] == (site.lat, site.lon, fusion.CLIMATOLOGY_START, on + timedelta(days=7))
        assert requested["hourly"] == (on - timedelta(days=30), on + timedelta(days=3))
        assert card.mode == "replay"

    def test_missing_weather_raises_data_unavailable(self, world: FakeWorld, monkeypatch: pytest.MonkeyPatch) -> None:
        def broken(*args: Any, **kwargs: Any) -> Any:
            raise OSError("offline and not cached")

        monkeypatch.setattr(fusion, "load_daily", broken)
        with pytest.raises(fusion.DataUnavailableError):
            fusion.build_risk_card(WHEAT, date(2024, 5, 20))

    def test_future_date_and_invalid_inputs_rejected(self, world: FakeWorld) -> None:
        with pytest.raises(ValueError):
            fusion.build_risk_card(WHEAT, TODAY + timedelta(days=1))
        with pytest.raises(ValueError):
            replay_card(world, price_eur_t=-1.0)
        with pytest.raises(ValueError):
            replay_card(world, efficacy=2.0)

    def test_all_emitted_keys_are_translated(self, world: FakeWorld) -> None:
        scenarios: list[RiskCard] = []
        world.risks = [risk("septoria_tritici", 0.9), risk("yellow_rust", 0.5), risk("brown_rust", 0.2, fc=[0.95]),
                       risk("powdery_mildew", 0.05), risk("fusarium_head_blight", 0.4)]
        scenarios.append(replay_card(world, m4_scores={"yellow_rust": 0.2}))
        world.gs, world.drought, world.topsoil_pct = gstage(33), drought("alert", deficit=180.0), None
        scenarios.append(replay_card(world, field=WHEAT_IRR, precip=0.0, m1_cdi_class="warning"))
        world.disease_error = True
        scenarios.append(replay_card(world))
        catalogue = explain.catalog("en")
        missing = {k for card in scenarios for k in emitted_keys(card)} - set(catalogue)
        assert not missing, f"keys without EN text: {sorted(missing)}"


# ================================================================================================
# Explanations / i18n
# ================================================================================================
def _raw(lang: str) -> dict[str, str]:
    return json.loads((explain.I18N_DIR / f"{lang}.json").read_text(encoding="utf-8"))


class TestExplain:
    def test_catalogues_have_identical_keys_and_placeholders(self) -> None:
        en = _raw("en")
        for lang in explain.SUPPORTED_LANGS:
            cat = _raw(lang)
            assert set(cat) == set(en), f"{lang}: {sorted(set(cat) ^ set(en))}"
            for key, text in cat.items():
                assert text.strip(), f"{lang}:{key} empty"
                assert explain.placeholders(text) == explain.placeholders(en[key]), f"{lang}:{key}"
        assert ";" not in "".join(_raw("el").values()), "';' is the question mark in Greek"

    def test_every_key_used_in_engine_source_exists(self) -> None:
        pattern = re.compile(r"\"((?:rec|limit|driver|level|decision|drought|disease|gs|kind|source)\.[a-z0-9_.\-]+)\"")
        used: set[str] = set()
        for name in ("fusion.py", "timeseries.py"):   # modules that emit keys (explain.py only renders)
            used |= {k for k in pattern.findall((ENGINE_DIR / name).read_text(encoding="utf-8")) if not k.endswith(".")}
        missing = used - set(_raw("en"))
        assert not missing, sorted(missing)
        assert {"rec.fungicide", "rec.irrigation", "rec.nitrogen_delay", "limit.replay_perfect_forecast"} <= used

    def test_keys_of_other_modules_are_covered(self) -> None:
        en = set(_raw("en"))
        expected = {f"disease.{d}" for d in fusion.DISEASE_IDS} | {f"drought.{c}" for c in fusion.DROUGHT_CLASSES}
        expected |= {f"level.{lv}" for lv in ("low", "moderate", "high")}
        expected |= {f"decision.{d}" for d in ("treat", "do_not_treat", "borderline")}
        expected |= {key for _, _, key in fusion._GS_LABELS}
        assert expected <= en
        rules = pytest.importorskip("agroduet.disease.rules")
        assert set(getattr(rules, "DRIVER_KEYS", {})) <= en
        indicators = pytest.importorskip("agroduet.drought.indicators")
        lim = {v for k, v in vars(indicators).items() if k.startswith("LIM_") and isinstance(v, str)}
        assert lim <= en, sorted(lim - en)
        edge_rules = pytest.importorskip("agroduet.edge.rules")
        assert set(getattr(edge_rules, "MESSAGE_KEYS", {}).values()) <= en

    def test_render_all_languages(self) -> None:
        params = {"disease": "disease.yellow_rust", "score_pct": 72, "level": "level.high", "gs": "gs.stem_elongation",
                  "zadoks": 32, "avoidable": 125.4, "cost": 60.0, "net": 65.4, "yield_pot": 8.1,
                  "cdi_class": "drought.alert", "window_end": "2026-06-03"}
        en = explain.render("rec.fungicide", params, "en")
        assert "Yellow (stripe) rust" in en and "8.1 t/ha" in en and "+65 €/ha" in en and "2026-06-03" in en
        de = explain.render("rec.fungicide", params, "de")
        assert "Gelbrost" in de and "8,1 t/ha" in de and "03.06.2026" in de and "BBCH 32" in de
        lt = explain.render("rec.fungicide", params, "lt")
        assert "Geltonosios rūdys" in lt and "8,1 t/ha" in lt and "Bamblėjimas" in lt and "2026-06-03" in lt
        el = explain.render("rec.fungicide", params, "el")
        assert "Κίτρινη σκωρίαση" in el and "8,1 t/ha" in el and "03/06/2026" in el and "Συναγερμός" in el

    def test_fallbacks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert explain.normalize_lang("de-AT") == "de" and explain.normalize_lang("fr") == "en"
        assert explain.normalize_lang(None) == "en"
        assert explain.render("rec.no_action", {"gs": "gs.tillering", "zadoks": 25, "cdi_class": "drought.normal"},
                              "fr").startswith("No action needed today")
        assert explain.render("rec.totally_new_message", {}, "de") == "Totally new message"
        assert explain.translate("driver.some_future_driver", "lt") == "Some future driver"
        # a key missing in a translation falls back to English
        original = explain._load

        def without_key(lang: str) -> dict[str, str]:
            data = dict(original(lang))
            if lang == "de":
                data.pop("rec.scouting_no_data", None)
            return data

        monkeypatch.setattr(explain, "_load", without_key)
        assert explain.render("rec.scouting_no_data", {}, "de") == _raw("en")["rec.scouting_no_data"]

    def test_value_formatting(self) -> None:
        assert explain.format_value(None, ".1f", "en") == explain.MISSING
        assert explain.format_value(float("nan"), ".1f", "de") == explain.MISSING
        assert explain.format_value(-0.4, "+.0f", "en") == "+0"
        assert explain.format_value(-0.04, ".1f", "de") == "0,0"
        assert explain.format_value(np.float64(2.25), ".1f", "lt") == "2,2"
        assert explain.format_value(np.int64(7), None, "el") == "7"
        assert explain.format_value(date(2026, 5, 1), None, "el") == "01/05/2026"
        assert explain.format_value(["disease.net_blotch", "disease.brown_rust"], None, "de") == "Netzflecken, Braunrost"
        assert explain.format_value("not.a.key", None, "en") == "not.a.key"
        # missing parameter renders as a dash instead of raising
        assert explain.MISSING in explain.render("rec.scouting_drought", {}, "en")


# ================================================================================================
# Time series plumbing (B1/B2 functions replaced by fakes)
# ================================================================================================
def test_field_timeseries_plumbing(monkeypatch: pytest.MonkeyPatch) -> None:
    start, end = date(2024, 4, 1), date(2024, 4, 30)
    daily = make_daily(date(2023, 9, 1), date(2024, 5, 10), precip=2.0)
    hourly = make_hourly(start - timedelta(days=30), end)

    def fake_spi(precip: pd.Series, scale: int) -> pd.Series:
        assert scale == 90
        return pd.Series(0.5, index=precip.index)

    def fake_series(crop: str, sowing: date, d: pd.DataFrame, **kwargs: Any) -> pd.Series:
        idx = pd.date_range(sowing, pd.DatetimeIndex(d.index).max(), freq="D")
        return pd.Series(np.minimum(np.arange(len(idx)) // 7, 99), index=idx, name="zadoks")

    def fake_risk_series(crop: str, h: pd.DataFrame, d: Any, z: pd.Series) -> dict[str, pd.DataFrame]:
        assert z.index.min() <= pd.Timestamp(start)
        idx = pd.date_range(start - timedelta(days=30), end, freq="D")
        return {"septoria_tritici": pd.DataFrame({"score": np.linspace(0, 1, len(idx))}, index=idx)}

    fakes = {
        "spi": fake_spi,
        "root_zone_soil_moisture": lambda d: pd.Series(0.3, index=d.index),
        "soil_moisture_percentile": lambda s: pd.Series(np.where(s.notna(), 42.0, np.nan), index=s.index),
        "season_sowing_date": lambda field, on: date(on.year if on.month >= 10 else on.year - 1, 10, 8),
        "growth_stage_series": fake_series,
        "DISEASES_BY_CROP": {"winter_wheat": ["septoria_tritici", "yellow_rust"]},
        "daily_risk_series": fake_risk_series,
    }
    monkeypatch.setattr(fusion, "_resolve", lambda name, *mods: fakes[name])
    monkeypatch.setattr(fusion, "today", lambda *_a, **_k: TODAY)
    out = timeseries.field_timeseries(WHEAT, start, end, daily=daily, hourly=hourly)
    n = (end - start).days + 1
    assert out["dates"][0] == "2024-04-01" and len(out["dates"]) == n
    assert out["spi_3"] == [0.5] * n
    assert out["soil_moisture_percentile"] == [42.0] * n
    assert all(isinstance(z, int) for z in out["zadoks"])
    assert out["disease"]["septoria_tritici"][-1] == 1.0
    assert out["disease"]["yellow_rust"] == [None] * n        # no frame for that disease -> nulls
    assert out["unavailable"] == [] and out["precip"] == [2.0] * n
    with pytest.raises(ValueError):
        timeseries.field_timeseries(WHEAT, end, start, daily=daily, hourly=hourly)


def test_helpers_split_window_and_coverage() -> None:
    on = date(2024, 5, 20)
    hourly = make_hourly(on - timedelta(days=2), on + timedelta(days=2))
    hist, after = fusion.split_at(hourly, on)
    assert hist.index.max() == pd.Timestamp(on) + pd.Timedelta(hours=23)
    assert after.index.min() == pd.Timestamp(on + timedelta(days=1))
    assert fusion.split_at(None, on) == (None, None)
    win = fusion.window_after(make_daily(on, on + timedelta(days=10)), on, 3)
    assert list(win.index) == list(pd.date_range(on + timedelta(days=1), periods=3, freq="D"))
    rain, days = fusion.precip_sum(make_daily(on, on + timedelta(days=2), precip=2.0), on, 5)
    assert rain == pytest.approx(4.0) and days == 2
    gappy = hourly.copy()
    gappy.loc[gappy.index[:24], "temp"] = np.nan
    cov = fusion.hourly_coverage(gappy, pd.Timestamp(on - timedelta(days=2)), pd.Timestamp(on))
    assert cov == pytest.approx(0.5)
    lat, lon = fusion.field_centroid(WHEAT)
    assert abs(lat - 51.8106) < 0.001 and abs(lon - 11.7032) < 0.001
    assert fusion.weather_point(WHEAT) == (config.SITES["dlg-bernburg"].lat, config.SITES["dlg-bernburg"].lon)
    assert math.isclose(fusion.mean_temperature(make_daily(on - timedelta(days=9), on, tmean=7.0), on), 7.0)


# ================================================================================================
# Integration with the real B1 (drought) and B2 (phenology, disease) modules on committed ERA5
# fixtures (offline, full 1991-2020 climatology). Assertions are deliberately qualitative so that
# B1/B2 can tune their heuristics without breaking the engine contract test.
# ================================================================================================
def _fixture(name: str, index: str) -> pd.DataFrame:
    path = config.FIXTURE_DIR / name
    if not path.exists():
        pytest.skip(f"fixture {name} not available")
    df = pd.read_csv(path, index_col=index, parse_dates=[index])
    df.index = pd.DatetimeIndex(df.index, name=index)
    return df.astype("float64")


@pytest.fixture(scope="module")
def dlg_weather() -> dict[str, pd.DataFrame]:
    pytest.importorskip("agroduet.drought.indicators")
    pytest.importorskip("agroduet.disease.rules")
    return {"daily": _fixture("weather_daily_dlg.csv", "date"),
            "hourly_2018": _fixture("weather_hourly_dlg_2018.csv", "time"),
            "hourly_2024": _fixture("weather_hourly_dlg_2024.csv", "time")}


class TestIntegrationWithB1B2:
    @pytest.fixture(autouse=True)
    def _offline(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(fusion, "today", lambda *_a, **_k: TODAY)
        monkeypatch.setattr(fusion, "load_ndvi", lambda field, on: None)

        def forbidden(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("no network access expected")

        for name in ("load_daily", "load_hourly", "load_forecast_daily", "load_forecast_hourly"):
            monkeypatch.setattr(fusion, name, forbidden)

    def test_drought_year_2018_rainfed_vs_irrigated(self, dlg_weather: dict[str, pd.DataFrame]) -> None:
        # B1 (complete 1991-2020 reference): the 2018 class history first shows 'warning' on 2018-06-10.
        on = date(2018, 6, 20)
        cards = {f.id: fusion.build_risk_card(f, on, daily_hist=dlg_weather["daily"],
                                              hourly_hist=dlg_weather["hourly_2018"], lang="en")
                 for f in (WHEAT, WHEAT_IRR)}
        rainfed, irrigated = cards[WHEAT.id], cards[WHEAT_IRR.id]
        from agroduet.drought import assess_drought

        reference = assess_drought(WHEAT, on, dlg_weather["daily"]).status
        for card in cards.values():
            RiskCard.model_validate(json.loads(card.model_dump_json()))
            assert card.mode == "replay" and card.drought.source == "agroduet-indicators"
            assert card.drought.spi_3 is not None and card.drought.soil_moisture_percentile is not None
            # same indicator values as B1 on the complete record (full 1991-2020 reference, causal values)
            assert (card.drought.spi_3, card.drought.soil_moisture_percentile) == (
                reference.spi_3, reference.soil_moisture_percentile)
            assert 61 <= card.growth_stage.zadoks <= 80            # flowering - grain fill in late June
            assert {d.disease for d in card.diseases} == {"septoria_tritici", "yellow_rust", "brown_rust",
                                                          "powdery_mildew", "fusarium_head_blight"}
            assert not (emitted_keys(card) - set(explain.catalog("en")))
            lims = {k for r in card.recommendations for k in r.explanation.limitations}
            assert "limit.replay_reference_period" in lims and "limitation.short_climatology" not in lims
        assert rainfed.drought.cdi_class in ("watch", "warning", "alert")   # summer 2018 drought
        ypot = {cid: next(r.economic.yield_potential_t_ha for r in c.recommendations if r.economic)
                for cid, c in cards.items()}
        assert ypot[WHEAT.id] < WHEAT.expected_yield_t_ha                 # drought lowers attainable yield
        assert not any(r.kind == "irrigation" for r in rainfed.recommendations)
        # irrigated plot: the water balance includes the assumed earlier applications, so its deficit is
        # far below the rain-fed deficit and consistent with the advice and the attainable yield
        assert irrigated.drought.water_deficit_mm < rainfed.drought.water_deficit_mm - 50
        irr = [r for r in irrigated.recommendations if r.kind == "irrigation"]
        for r in irr:
            assert r.amount is None or (0 < r.amount <= fusion.IRRIGATION_MAX_APPLICATION_MM and r.amount % 5 == 0)
        stressed = irrigated.drought.water_deficit_mm > 0.55 * WHEAT_IRR.soil_field_capacity_mm
        assert (ypot[WHEAT_IRR.id] < WHEAT_IRR.expected_yield_t_ha) == stressed

    def test_irrigation_advice_is_not_repeated_on_consecutive_days(self, dlg_weather: dict[str, pd.DataFrame]) -> None:
        """Regression (review 2026-11-30): on 2018-06-18..22 the irrigated plot got a priority-1 advice of
        about 155 mm EVERY day (about 780 mm in 5 days if followed). With the assumed history the
        advised applications are capped and at least IRRIGATION_MIN_INTERVAL_DAYS apart."""
        advised: list[tuple[date, float]] = []
        for k in range(10):
            on = date(2018, 6, 14) + timedelta(days=k)
            card = fusion.build_risk_card(WHEAT_IRR, on, daily_hist=dlg_weather["daily"],
                                          hourly_hist=dlg_weather["hourly_2018"], lang="en")
            advised += [(on, r.amount) for r in card.recommendations if r.kind == "irrigation" and r.priority == 1]
        assert advised, "a dry June 2018 should trigger at least one irrigation advice"
        assert all(a <= fusion.IRRIGATION_MAX_APPLICATION_MM for _, a in advised)
        days = [d for d, _ in advised]
        assert all((b - a).days >= fusion.IRRIGATION_MIN_INTERVAL_DAYS for a, b in zip(days, days[1:]))
        assert sum(a for _, a in advised) <= 30.0 * (1 + 9 // fusion.IRRIGATION_MIN_INTERVAL_DAYS)

    def test_normal_spring_2024_in_lithuanian(self, dlg_weather: dict[str, pd.DataFrame]) -> None:
        card = fusion.build_risk_card(WHEAT, date(2024, 5, 20), daily_hist=dlg_weather["daily"],
                                      hourly_hist=dlg_weather["hourly_2024"], lang="lt")
        assert 30 <= card.growth_stage.zadoks <= 75
        assert all(0.0 <= d.score <= 1.0 for d in card.diseases)
        texts = " ".join(r.explanation.text for r in card.recommendations)
        assert "BBCH" in texts and "€/ha" in texts
        assert "limit.replay_perfect_forecast" in card.recommendations[0].explanation.limitations

    def test_acheleia_barley_with_m1_and_m4(self) -> None:
        pytest.importorskip("agroduet.drought.indicators")
        pytest.importorskip("agroduet.disease.rules")
        daily = _fixture("weather_daily_ach.csv", "date")
        hourly = _fixture("weather_hourly_ach_2025.csv", "time")
        field = config.FIELDS["ach-wb-01"]
        card = fusion.build_risk_card(field, date(2025, 3, 15), daily_hist=daily, hourly_hist=hourly, lang="el",
                                      m1_cdi_class=3, m4_scores={"net_blotch": 0.7})
        assert card.drought.cdi_class == "alert" and card.drought.source == "nostradamus-m1"   # EDO level 3
        assert {d.disease for d in card.diseases} == {"net_blotch", "yellow_rust", "brown_rust", "powdery_mildew"}
        nb = next(d for d in card.diseases if d.disease == "net_blotch")
        assert nb.source == "nostradamus-m4" and nb.score == 0.7
        assert {"nostradamus-m1-cdi", "nostradamus-m4-disease-risk"} <= {s.id for s in card.data_sources}
        assert not (emitted_keys(card) - set(explain.catalog("el")))

    def test_no_crop_on_15_november_at_acheleia(self) -> None:
        """Regression D3: between harvest and the next sowing the card reported the previous season's crop
        as Zadoks 92 ('Ripening'), e.g. on every 15 November at ach-wb-01 (sown 20 November), while the time
        series showed no stage. The card now applies the time series' post-ripeness rule and reports no crop."""
        pytest.importorskip("agroduet.drought.indicators")
        pytest.importorskip("agroduet.disease.rules")
        daily = _fixture("weather_daily_ach.csv", "date")
        field = config.FIELDS["ach-wb-01"]
        assert (field.sowing_date.month, field.sowing_date.day) == (11, 20)
        on = date(2024, 11, 15)
        hourly = make_hourly(on - timedelta(days=30), on + timedelta(days=3))   # no hourly ERA5 fixture for November
        card = fusion.build_risk_card(field, on, daily_hist=daily, hourly_hist=hourly, lang="en")
        gs = card.growth_stage
        assert (gs.zadoks, gs.label_key, gs.gdd_since_sowing) == (0, "gs.no_crop", 0.0)
        assert [(r.kind, r.explanation.summary_key) for r in card.recommendations] == [("no_action", "rec.no_crop")]
        assert card.recommendations[0].explanation.params["sowing"] == "2024-11-20"
        assert all(d.score == 0.0 for d in card.diseases) and card.overall_level == "low"
        for lang in explain.SUPPORTED_LANGS:
            assert not (emitted_keys(card) - set(explain.catalog(lang)))
        # the time series has no stage on that day either, and both agree on the days around it
        z = timeseries._zadoks_series(field, daily[daily.index <= pd.Timestamp(on)], on - timedelta(days=200), on)
        assert pd.isna(z.get(pd.Timestamp(on)))
        # the previous season's crop at the same date of other years (the S5 dry-run dates)
        for year in (2019, 2021, 2023, 2025):
            day = date(year, 11, 15)
            assert fusion.compute_growth_stage(field, day, daily[daily.index <= pd.Timestamp(day)]).label_key == "gs.no_crop"

    def test_card_growth_stage_follows_the_time_series_around_harvest_and_sowing(self) -> None:
        """D3: day by day, the card shows 'no crop' exactly on the days on which the time series has no
        stage, and otherwise the time series' Zadoks code (ripe crop until POST_RIPE_DAYS after Zadoks 92)."""
        daily = _fixture("weather_daily_ach.csv", "date")
        field = config.FIELDS["ach-wb-01"]
        days = [date(2024, 6, 1) + timedelta(days=k) for k in range(45)] + \
               [date(2024, 11, 10) + timedelta(days=k) for k in range(16)]
        z = timeseries._zadoks_series(field, daily[daily.index <= pd.Timestamp(days[-1])], days[0], days[-1])
        seen = set()
        for day in days:
            gs = fusion.compute_growth_stage(field, day, daily[daily.index <= pd.Timestamp(day)])
            ts = z.get(pd.Timestamp(day))
            if pd.isna(ts):
                assert gs.label_key == "gs.no_crop" and gs.zadoks == 0, day
                seen.add("no_crop")
            else:
                assert gs.zadoks == int(ts) and gs.label_key != "gs.no_crop", day
                seen.add("ripe" if gs.zadoks >= timeseries.RIPE_ZADOKS else "growing")
        assert seen == {"growing", "ripe", "no_crop"}        # the window covers all three states


def _ndvi_frame(start: date, end: date) -> pd.DataFrame:
    idx = pd.date_range(start, end, freq="10D", name="date")
    return pd.DataFrame({"ndvi_mean": 0.6, "ndvi_p10": 0.5, "ndvi_p90": 0.7, "valid_fraction": 1.0}, index=idx)


def test_ndvi_cache_first_live_opt_in_fixture_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """B3 NDVI: cache-only by default, live reads only with AGRODUET_RISKCARD_EO=1 (never offline),
    committed fixture as fallback, no scene after the card date, never raises."""
    on = date(2024, 5, 20)
    calls: list[dict[str, Any]] = []
    state: dict[str, Any] = {"empty": False, "raise": False, "fixture": None}

    class Stac:
        def __init__(self, url: str, *, offline: bool | None = None) -> None:
            self.offline = offline

        def close(self) -> None:
            pass

    class Backend:
        def __init__(self, **kwargs: Any) -> None:
            self.stac = kwargs.get("stac")
            calls.append(kwargs)

        def ndvi_timeseries(self, geometry: dict, start: date, end: date, max_cloud: float = 60) -> pd.DataFrame:
            calls[-1].update(start=start, end=end, max_cloud=max_cloud)
            if state["raise"]:
                raise OSError("COG read failed")
            return _ndvi_frame(start, end).iloc[:0] if state["empty"] else _ndvi_frame(start, end)

    fakes = {"StacEOBackend": Backend, "NostradamusStac": Stac, "stac_url_for": lambda c: f"https://{c}.example/stac",
             "load_ndvi_fixture": lambda field_id: state["fixture"]}
    monkeypatch.setattr(fusion, "_resolve", lambda name, *mods: fakes[name])
    monkeypatch.setattr(fusion.config, "OFFLINE", False)
    monkeypatch.delenv("AGRODUET_OFFLINE", raising=False)
    monkeypatch.delenv("AGRODUET_RISKCARD_EO", raising=False)

    df = fusion.load_ndvi(WHEAT, on)                                   # default: B3 cache only
    assert calls[-1]["offline"] is True and calls[-1]["stac"].offline is True and calls[-1]["country"] == "DE"
    assert (calls[-1]["start"], calls[-1]["end"]) == (fusion.EO_ARCHIVE_START, date(2024, 12, 31))
    assert calls[-1]["max_cloud"] == fusion.EO_MAX_CLOUD
    assert df is not None and df.index.max() <= pd.Timestamp(on) and df.attrs["ndvi_origin"] == "cache"

    monkeypatch.setenv("AGRODUET_RISKCARD_EO", "1")                    # opt-in: live reads allowed
    df = fusion.load_ndvi(WHEAT, on)
    assert "offline" not in calls[-1] and "stac" not in calls[-1] and df.attrs["ndvi_origin"] == "live"
    monkeypatch.setenv("AGRODUET_OFFLINE", "1")                        # offline wins over the opt-in
    fusion.load_ndvi(WHEAT, on)
    assert calls[-1]["offline"] is True
    monkeypatch.delenv("AGRODUET_OFFLINE")

    state.update(empty=True, fixture=_ndvi_frame(date(2020, 1, 5), date(2024, 12, 20)))  # nothing cached
    df = fusion.load_ndvi(WHEAT, on)
    assert df is not None and df.attrs["ndvi_origin"] == "fixture" and df.index.max() <= pd.Timestamp(on)
    state.update(empty=False, **{"raise": True})                      # backend error -> fixture
    assert fusion.load_ndvi(WHEAT, on).attrs["ndvi_origin"] == "fixture"
    state.update(fixture=None)
    assert fusion.load_ndvi(WHEAT, on) is None                         # nothing at all -> None
    n = len(calls)
    assert fusion.load_ndvi(WHEAT, date(2018, 6, 20)) is None and len(calls) == n   # before the archive


def test_real_b3_ndvi_reaches_the_card_offline(monkeypatch: pytest.MonkeyPatch,
                                               dlg_weather: dict[str, pd.DataFrame]) -> None:
    """Real B3 code path without network: B3 cache (if present) or the committed Sentinel-2 fixture."""
    eo = pytest.importorskip("agroduet.data.eo_backends")
    fixture = eo.load_ndvi_fixture(WHEAT.id)
    if fixture is None:
        pytest.skip("NDVI fixture not available")
    monkeypatch.setenv("AGRODUET_OFFLINE", "1")
    monkeypatch.setattr(fusion, "today", lambda *_a, **_k: TODAY)
    on = date(2024, 5, 20)
    ndvi = fusion.load_ndvi(WHEAT, on)
    assert ndvi is not None and ndvi.attrs["ndvi_origin"] in ("cache", "fixture")
    expected = fixture.loc[fixture.index <= pd.Timestamp(on), "ndvi_mean"]
    assert list(ndvi.index) == list(expected.index)                               # same scenes, none after `on`
    assert np.allclose(ndvi["ndvi_mean"].to_numpy(float), expected.to_numpy(float), atol=1e-4, equal_nan=True)
    card = fusion.build_risk_card(WHEAT, on, daily_hist=dlg_weather["daily"], hourly_hist=dlg_weather["hourly_2024"])
    assert "nostradamus-germany-dc-s2_l2a" in {s.id for s in card.data_sources}


def test_ndvi_only_counts_when_recent_enough_to_affect_the_class() -> None:
    frame = _ndvi_frame(date(2020, 1, 5), date(2024, 12, 31))
    assert fusion.ndvi_lookback_days() == 36 * 10 + 16
    assert fusion.ndvi_contributes(frame, date(2024, 5, 20))
    assert fusion.ndvi_contributes(frame["ndvi_mean"], date(2025, 6, 1))          # Series input
    assert not fusion.ndvi_contributes(frame, date(2026, 11, 30))                # archive ended 2024
    assert not fusion.ndvi_contributes(frame.assign(ndvi_mean=np.nan), date(2024, 5, 20))
    assert not fusion.ndvi_contributes(None, date(2024, 5, 20))


def test_nostradamus_rasters_are_discovered(world: FakeWorld, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """M4 disease-risk and M1 CDI rasters (mock files in the assumed layout) override AgroDuet baselines."""
    m4 = pytest.importorskip("agroduet.disease.m4_adapter")
    pytest.importorskip("agroduet.drought.indicators")
    rasterio = pytest.importorskip("rasterio")
    from rasterio.transform import from_origin

    on = date(2024, 5, 20)
    ring = WHEAT.geometry["coordinates"][0]
    bbox = (min(p[0] for p in ring) - 0.001, min(p[1] for p in ring) - 0.001,
            max(p[0] for p in ring) + 0.001, max(p[1] for p in ring) + 0.001)
    m4.write_mock_m4_raster(str(tmp_path / f"septoria_tritici_{on:%Y%m%d}.tif"), bbox, 0.85, disease="septoria_tritici")
    profile = {"driver": "GTiff", "height": 10, "width": 10, "count": 1, "dtype": "uint8", "crs": "EPSG:4326",
               "transform": from_origin(bbox[0], bbox[3], (bbox[2] - bbox[0]) / 10, (bbox[3] - bbox[1]) / 10),
               "nodata": 255}
    with rasterio.open(tmp_path / f"cdi_{on:%Y%m%d}.tif", "w", **profile) as dst:
        dst.write(np.full((1, 10, 10), 3, dtype="uint8"))          # EDO CDI level 3 = alert
    monkeypatch.setenv("AGRODUET_M4_TEMPLATE", str(tmp_path / "{disease}_{yyyymmdd}.tif"))
    monkeypatch.setenv("AGRODUET_M1_TEMPLATE", str(tmp_path / "cdi_{yyyymmdd}.tif"))
    world.risks = [risk("septoria_tritici", 0.1), risk("brown_rust", 0.2)]

    card = replay_card(world, on=on)
    by = {d.disease: d for d in card.diseases}
    assert by["septoria_tritici"].source == "nostradamus-m4"
    assert by["septoria_tritici"].score == pytest.approx(0.85, abs=1e-3)
    assert by["brown_rust"].source == "agroduet-rules"                     # no raster for this disease
    assert card.drought.cdi_class == "alert" and card.drought.source == "nostradamus-m1"

    explicit = replay_card(world, on=on, m4_scores={"septoria_tritici": 0.3}, m1_cdi_class="watch")
    assert {d.disease: d.score for d in explicit.diseases}["septoria_tritici"] == 0.3
    assert explicit.drought.cdi_class == "watch"                           # explicit arguments win

    other_day = replay_card(world, on=on - timedelta(days=1))              # no rasters for that date
    assert all(d.source == "agroduet-rules" for d in other_day.diseases)
    assert other_day.drought.source == "agroduet-indicators"
