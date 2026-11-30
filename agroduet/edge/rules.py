# SPDX-License-Identifier: Apache-2.0
"""Local alert rules evaluated on the edge node (Tier A) without any cloud round-trip.

Four rule families produce :class:`~agroduet.models.EdgeAlert` objects:

* ``infection_conditions`` - favourable leaf-wetness / humidity periods inside a disease-specific
  temperature window (one rule per disease).
* ``soil_moisture_critical`` - volumetric soil moisture below the readily-available-water threshold.
* ``frost`` and ``heat_stress`` - air-temperature thresholds.

Where the infection thresholds come from
----------------------------------------
:func:`load_infection_rules` takes the temperature windows and durations from
:mod:`agroduet.disease.thresholds`, the dependency-free module that the cloud-tier disease rules
:mod:`agroduet.disease.rules` (B2; literature sources are cited there, e.g. de Vallavieille-Pope et al.
1995 for rust dew periods, Gilchrist & Dubin 2002 for septoria, Mathre 1982 via Kosiada 2008 for net
blotch, Ireta 1989 via Gilchrist & Dubin 2002 for FHB) use as well, so edge and cloud use the *same*
numbers without the edge node loading pandas or numpy (fix of defect D6, 2026-11-30):

* ``wet_spell`` diseases (yellow rust, brown rust, net blotch): a continuous favourable spell
  (leaf wet and temperature in window) at least as long as the temperature-dependent requirement
  ``spell_need`` evaluated at the spell's running mean temperature; the alert is raised in the slot
  in which the running duration first meets the requirement. The cloud rule dates its daily
  infection event the same way (to the hour the requirement is first met), so both tiers are causal.
* septoria (cloud: rain splash plus >= 24 favourable wet hours in 48 h), powdery mildew (cloud:
  >= 6 humid, rain-free hours in 10-22 degC per day and < 5 mm rain) and FHB (cloud: >= 40 h of
  10-30 degC with RH >= 95 % or rain within 72 h) are evaluated as **trailing windows** on the edge
  instead of calendar days - a streaming approximation of the cloud rule.

The "high" level (twice the required spell duration, or 1.5 x the window threshold), all edge
specific combinations, and the fallback :data:`DEFAULT_INFECTION_RULES` (used only if the disease
module cannot be imported) are **heuristics, to be calibrated with DLG/ECoE observations in
Sprint 3**. The alerts are an offline early-warning trigger ("conditions occurred"), not a disease
model; the risk card uses :mod:`agroduet.disease` or NOSTRADAMUS M4.

Other thresholds
----------------
* Soil moisture uses the readily-available-water concept of FAO-56 (Allen, R.G., Pereira, L.S.,
  Raes, D., Smith, M., 1998. *Crop evapotranspiration - Guidelines for computing crop water
  requirements.* FAO Irrigation and Drainage Paper 56, Rome; Chapter 8, Eq. 83 ``RAW = p TAW``,
  Table 22: p = 0.55 for winter wheat and barley). Applying it to a point sensor reading instead of
  the root-zone mean, the "severe" fraction 0.80 and the default field capacity / wilting point
  (0.34 / 0.14 m3 m-3, typical silt-loam values) are **heuristics, to be calibrated with DLG/ECoE
  observations in Sprint 3** (replace with the site's measured soil hydraulic data).
* Frost (0 / -2 degC) and heat stress (30 / 34 degC) thresholds and the plausibility ranges in
  :data:`VARIABLE_SPECS` are **heuristics, to be calibrated with DLG/ECoE observations in Sprint 3**.

Mechanics
---------
Readings arrive one variable at a time. Temperature, leaf wetness, humidity and precipitation are
combined per time slot (default 15 min); a slot is evaluated when the first reading of a later slot
arrives (or on :meth:`RuleEngine.flush`). Leaf wetness comes from the sensor (``>= 0.5`` = wet) or,
without one, from the contract proxy rh >= 90 % or precipitation >= 0.1 mm. Missing data (gap >
``max_gap_minutes``) ends running spells; missing slots never count as favourable (conservative).
Threshold rules use hysteresis, so one episode yields one alert plus at most one escalation to
``high``. Alert ids are deterministic (UUID-5 of device, kind, target, level and episode start):
the cloud can recompute exactly the same alerts from the synced events with
:func:`evaluate_events` and de-duplicate them.
"""
from __future__ import annotations

import math
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from ..disease import thresholds as th   # standard library only (no pandas / numpy on the edge node)
from ..models import EdgeAlert, EdgeEvent

__all__ = [
    "VariableSpec", "VARIABLE_SPECS", "normalize_reading",
    "InfectionRule", "DEFAULT_INFECTION_RULES", "load_infection_rules", "rules_from_disease_module",
    "rules_from_shared_thresholds", "SHARED_RULES_SOURCE",
    "SoilMoistureRule", "TemperatureRule", "RuleEngine", "evaluate_events", "MESSAGE_KEYS", "make_alert",
]

_ALERT_NS = uuid.UUID("6f0c1a52-8f3e-5b6e-9a51-2a6d3c0e7b11")  # fixed namespace for alert ids
_LEVEL_RANK = {None: 0, "moderate": 1, "high": 2}

MESSAGE_KEYS: dict[str, str] = {
    "infection_conditions": "alert.infection_conditions",
    "soil_moisture_critical": "alert.soil_moisture_critical",
    "frost": "alert.frost",
    "heat_stress": "alert.heat_stress",
}


# ------------------------------------------------------------------------------------ QC / units
@dataclass(frozen=True)
class VariableSpec:
    """Canonical unit (UDUNITS-style string) and plausible range of one edge variable."""
    unit: str
    lo: float
    hi: float
    description: str = ""


VARIABLE_SPECS: dict[str, VariableSpec] = {
    "air_temperature": VariableSpec("degC", -45.0, 50.0, "air temperature at screen height"),
    "relative_humidity": VariableSpec("%", 0.0, 100.0, "relative humidity"),
    "precipitation": VariableSpec("mm", 0.0, 100.0, "precipitation sum over the reading interval"),
    "leaf_wetness": VariableSpec("1", 0.0, 1.0, "fraction of the reading interval the leaf sensor was wet"),
    "soil_moisture_10cm": VariableSpec("m3 m-3", 0.0, 0.65, "volumetric soil water content, 10 cm"),
    "soil_moisture_30cm": VariableSpec("m3 m-3", 0.0, 0.65, "volumetric soil water content, 30 cm"),
    "soil_moisture_50cm": VariableSpec("m3 m-3", 0.0, 0.65, "volumetric soil water content, 50 cm"),
    "soil_temperature_10cm": VariableSpec("degC", -30.0, 50.0, "soil temperature, 10 cm"),
    "wind_speed": VariableSpec("m s-1", 0.0, 75.0, "wind speed"),
    "solar_radiation": VariableSpec("W m-2", 0.0, 1500.0, "global (shortwave downwelling) irradiance"),
    "air_pressure": VariableSpec("hPa", 500.0, 1100.0, "station air pressure"),
}

_UNIT_ALIASES = {
    "°c": "degC", "c": "degC", "degc": "degC", "cel": "degC", "celsius": "degC",
    "degree_celsius": "degC", "percent": "%", "pct": "%", "mm": "mm",
    "m3/m3": "m3 m-3", "m³/m³": "m3 m-3", "m3 m-3": "m3 m-3", "m3.m-3": "m3 m-3",
    "m/s": "m s-1", "m s-1": "m s-1", "w/m2": "W m-2", "w/m²": "W m-2", "w m-2": "W m-2",
    "hpa": "hPa", "mbar": "hPa", "kpa": "kPa", "pa": "Pa", "k": "K", "km/h": "km h-1",
    "km h-1": "km h-1", "1": "1", "fraction": "1", "": "1",
}
_CONVERSIONS: dict[tuple[str, str], Any] = {
    ("K", "degC"): lambda v: v - 273.15,
    ("%", "m3 m-3"): lambda v: v / 100.0,
    ("%", "1"): lambda v: v / 100.0,
    ("kPa", "hPa"): lambda v: v * 10.0,
    ("Pa", "hPa"): lambda v: v / 100.0,
    ("km h-1", "m s-1"): lambda v: v / 3.6,
}


def normalize_reading(variable: str, value: float, unit: str) -> tuple[float, str, str]:
    """Convert a raw reading to the canonical unit and assign a QC flag.

    Returns ``(value, unit, qc)``: ``qc`` is ``"ok"``, ``"suspect"`` (unit not recognised, value kept
    as is) or ``"bad"`` (outside the plausible range of :data:`VARIABLE_SPECS`).

    Raises:
        ValueError: for unknown variables or non-finite values (NaN/inf cannot be stored as JSON).
    """
    spec = VARIABLE_SPECS.get(variable)
    if spec is None:
        raise ValueError(f"unknown edge variable {variable!r}")
    value = float(value)
    if not math.isfinite(value):
        raise ValueError(f"non-finite value for {variable}: {value!r}")
    canon = _UNIT_ALIASES.get(unit.strip().lower(), unit.strip())
    if canon != spec.unit:
        conv = _CONVERSIONS.get((canon, spec.unit))
        if conv is None:
            return value, unit, "suspect"
        value, canon = float(conv(value)), spec.unit
    qc = "ok" if spec.lo <= value <= spec.hi else "bad"
    return value, canon, qc


# ------------------------------------------------------------------------------------ rule specs
@dataclass(frozen=True)
class InfectionRule:
    """One infection-condition trigger.

    ``mode`` defines a favourable slot: ``wet`` = leaf wet and t_min <= T <= t_max; ``humid_dry`` =
    T in window, rh >= rh_min and no rain; ``warm_humid`` = T in window and (rh >= rh_min or rain).
    ``event="spell"``: continuous favourable duration >= :meth:`required_hours` (``spell_need``
    interpolated at the spell's mean temperature, else ``min_hours``). ``event="window"``:
    favourable hours within the trailing ``window_hours`` >= ``min_hours`` (optionally with rain
    >= ``splash_mm`` above ``splash_temp`` in the window, or total rain < ``max_rain_mm``).
    """
    disease: str
    mode: Literal["wet", "humid_dry", "warm_humid"] = "wet"
    t_min: float = 0.0
    t_max: float = 40.0
    event: Literal["spell", "window"] = "spell"
    spell_need: tuple[tuple[float, float], ...] = ()
    min_hours: float = 0.0
    window_hours: float = 0.0
    rh_min: float = th.LEAF_WET_RH_MIN
    splash_mm: float | None = None
    splash_temp: float = th.SPLASH_MIN_TEMP_C
    max_rain_mm: float | None = None
    crops: tuple[str, ...] = ()
    high_factor: float = 2.0
    source: str = "edge-default-heuristic"

    def required_hours(self, temp: float) -> float:
        """Required continuous hours at ``temp`` (piecewise linear, inf outside the table)."""
        if not self.spell_need:
            return self.min_hours if self.min_hours > 0 else math.inf
        return th.interp_hours(self.spell_need, temp)


#: Fallback only (used if the shared thresholds of :mod:`agroduet.disease.thresholds` cannot be read):
#: heuristic wet-spell triggers, to be calibrated with DLG/ECoE observations in Sprint 3.
DEFAULT_INFECTION_RULES: tuple[InfectionRule, ...] = (
    InfectionRule("septoria_tritici", t_min=10.0, t_max=25.0, min_hours=12.0, crops=("winter_wheat",)),
    InfectionRule("yellow_rust", t_min=5.0, t_max=15.0, min_hours=6.0,
                  crops=("winter_wheat", "winter_barley", "spring_barley")),
    InfectionRule("brown_rust", t_min=15.0, t_max=25.0, min_hours=6.0,
                  crops=("winter_wheat", "winter_barley", "spring_barley")),
    InfectionRule("net_blotch", t_min=10.0, t_max=25.0, min_hours=10.0, crops=("winter_barley", "spring_barley")),
    InfectionRule("fusarium_head_blight", t_min=15.0, t_max=30.0, min_hours=24.0, crops=("winter_wheat",)),
)


#: ``InfectionRule.source`` of the rules built from the shared thresholds (the cloud disease rules use
#: the same module, see :mod:`agroduet.disease.thresholds`).
SHARED_RULES_SOURCE = "agroduet.disease.thresholds"


def rules_from_shared_thresholds() -> tuple[InfectionRule, ...] | None:
    """Edge triggers built from the thresholds the cloud disease rules use (:mod:`agroduet.disease.thresholds`).

    Mirrors ``RULES`` (``spell_need`` and the temperature windows), ``SPLASH_MIN_MM``, ``SPLASH_MIN_TEMP_C``,
    ``DISEASES_BY_CROP`` and the event constants of the cloud's ``_event_series`` (>= 24 wet hours in 48 h
    for septoria, >= 6 humid hours and < 5 mm rain for mildew, >= 40 h of 10-30 degC with RH >= 95 % in 72 h
    for FHB). The shared module imports only the standard library, so this never loads pandas or numpy.
    Returns ``None`` when the module or an attribute is missing.
    """
    try:
        rules = th.RULES
        splash_mm, splash_t = float(th.SPLASH_MIN_MM), float(th.SPLASH_MIN_TEMP_C)
        by_crop = th.DISEASES_BY_CROP
    except Exception:  # module refactored: caller falls back to local defaults
        return None
    out: list[InfectionRule] = []
    src = SHARED_RULES_SOURCE
    for name, r in rules.items():
        crops = tuple(c for c, ds in by_crop.items() if name in ds)
        ev = getattr(r, "event_mode", None)
        if ev == "wet_spell":
            out.append(InfectionRule(name, mode=r.hour_mode, t_min=r.t_min, t_max=r.t_max, event="spell",
                                     spell_need=tuple(tuple(p) for p in r.spell_need), rh_min=r.rh_min,
                                     crops=crops, source=src))
        elif ev == "splash_wet_window":
            out.append(InfectionRule(name, mode=r.hour_mode, t_min=r.t_min, t_max=r.t_max, event="window",
                                     min_hours=float(th.SEPTORIA_WET_HOURS_MIN),
                                     window_hours=float(th.SEPTORIA_WET_WINDOW_HOURS), splash_mm=splash_mm,
                                     splash_temp=splash_t, crops=crops, high_factor=1.5, source=src))
        elif ev == "humid_day":
            out.append(InfectionRule(name, mode="humid_dry", t_min=r.t_min, t_max=r.t_max, event="window",
                                     min_hours=float(th.MILDEW_HUMID_HOURS_MIN),
                                     window_hours=float(th.MILDEW_WINDOW_HOURS), rh_min=r.rh_min,
                                     max_rain_mm=float(th.MILDEW_RAIN_MAX_MM), crops=crops, high_factor=1.5,
                                     source=src))
        elif ev == "fhb_window":
            out.append(InfectionRule(name, mode="warm_humid", t_min=float(th.FHB_EVENT_T_MIN),
                                     t_max=float(th.FHB_EVENT_T_MAX), event="window",
                                     min_hours=float(th.FHB_SATURATED_HOURS_MIN),
                                     window_hours=float(th.FHB_WINDOW_HOURS), rh_min=float(th.FHB_RH_MIN),
                                     crops=crops, high_factor=1.5, source=src))
    return tuple(out) or None


#: Former name (v0.1.0). The rules now come from the shared thresholds module instead of an import of
#: :mod:`agroduet.disease.rules` (which loads pandas).
rules_from_disease_module = rules_from_shared_thresholds


def load_infection_rules() -> tuple[InfectionRule, ...]:
    """Rules from the shared thresholds (:mod:`agroduet.disease.thresholds`), else :data:`DEFAULT_INFECTION_RULES`."""
    return rules_from_shared_thresholds() or DEFAULT_INFECTION_RULES


@dataclass(frozen=True)
class SoilMoistureRule:
    """Critical soil moisture from the FAO-56 readily-available-water concept (see module docs).

    moderate: theta <= FC - p * (FC - WP)          (readily available water used up)
    high:     theta <= FC - severe * (FC - WP)
    """
    field_capacity: float = 0.34
    wilting_point: float = 0.14
    p: float = 0.55
    severe: float = 0.80
    hysteresis: float = 0.01
    variables: tuple[str, ...] = ("soil_moisture_10cm", "soil_moisture_30cm")

    def thresholds(self) -> tuple[float, float]:
        taw = self.field_capacity - self.wilting_point
        return self.field_capacity - self.p * taw, self.field_capacity - self.severe * taw


@dataclass(frozen=True)
class TemperatureRule:
    """Air-temperature threshold rule; ``below=True`` for frost, ``False`` for heat (heuristic)."""
    kind: str
    moderate: float
    high: float
    below: bool
    hysteresis: float = 1.0


FROST_RULE = TemperatureRule("frost", moderate=0.0, high=-2.0, below=True)
HEAT_RULE = TemperatureRule("heat_stress", moderate=30.0, high=34.0, below=False)


# ------------------------------------------------------------------------------------ helpers
def _iso(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).isoformat()


def _floor(ts: datetime, minutes: int) -> datetime:
    epoch = int(ts.astimezone(timezone.utc).timestamp())
    step = minutes * 60
    return datetime.fromtimestamp(epoch - epoch % step, tz=timezone.utc)


def make_alert(device_id: str, kind: str, target: str | None, level: str, ts: datetime,
               episode_start: datetime) -> EdgeAlert:
    """Build an :class:`EdgeAlert` with a deterministic id (same inputs -> same id)."""
    key = f"{device_id}|{kind}|{target or ''}|{level}|{_iso(episode_start)}"
    return EdgeAlert(alert_id=str(uuid.uuid5(_ALERT_NS, key)), device_id=device_id, ts=ts,
                     kind=kind, target=target, level=level, message_key=MESSAGE_KEYS[kind],
                     triggered_locally=True)


@dataclass
class _Episode:
    start: str
    level: str | None = None
    hours: float = 0.0
    tsum: float = 0.0


# ------------------------------------------------------------------------------------ engine
@dataclass
class RuleEngine:
    """Stateful evaluator for one device. Feed events in time order with :meth:`update`.

    The state is JSON-serialisable and split in two parts so the edge node can persist it with
    every buffered event at low cost: :meth:`slot_state` (the open slot, small, every reading) and
    :meth:`state_dict` (episodes and the trailing history, written when :attr:`dirty`).
    """
    device_id: str
    crop: str | None = None
    interval_minutes: int = 15
    max_gap_minutes: int = 60
    infection_rules: Sequence[InfectionRule] | None = None
    soil_rule: SoilMoistureRule | None = field(default_factory=SoilMoistureRule)
    temperature_rules: Sequence[TemperatureRule] = (FROST_RULE, HEAT_RULE)
    # --- state (not constructor arguments)
    _slot: str | None = field(default=None, init=False, repr=False)
    _vals: dict[str, float] = field(default_factory=dict, init=False, repr=False)
    _last_closed: str | None = field(default=None, init=False, repr=False)
    _spells: dict[str, _Episode] = field(default_factory=dict, init=False, repr=False)
    _windows: dict[str, _Episode] = field(default_factory=dict, init=False, repr=False)
    _thr: dict[str, _Episode] = field(default_factory=dict, init=False, repr=False)
    _hist: list[list[float]] = field(default_factory=list, init=False, repr=False)
    late_readings: int = field(default=0, init=False)
    dirty: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        rules = self.infection_rules if self.infection_rules is not None else load_infection_rules()
        self._rules = [r for r in rules if not self.crop or not r.crops or self.crop in r.crops]
        self.rules_source = sorted({r.source for r in self._rules}) or ["none"]
        self._hist_slots = int(max([r.window_hours for r in self._rules] + [0.0]) * 60 / self.interval_minutes)

    @property
    def rules(self) -> list[InfectionRule]:
        """Infection rules active for this device (after the crop filter)."""
        return list(self._rules)

    # ---- public
    def update(self, ev: EdgeEvent) -> list[EdgeAlert]:
        """Process one reading; return alerts raised by it (often an empty list)."""
        if ev.device_id != self.device_id or ev.qc == "bad":
            return []
        alerts: list[EdgeAlert] = []
        ts = ev.ts.astimezone(timezone.utc)
        if ev.variable in ("air_temperature", "relative_humidity", "precipitation", "leaf_wetness"):
            alerts += self._slot_update(ev.variable, ev.value, ts)
        if ev.qc != "ok":
            return alerts  # suspect readings feed the slot but never trigger thresholds
        if ev.variable == "air_temperature":
            for rule in self.temperature_rules:
                alerts += self._threshold(rule.kind, None, ev.value, ts, rule.moderate, rule.high,
                                          rule.hysteresis, rule.below)
        elif self.soil_rule is not None and ev.variable in self.soil_rule.variables:
            moderate, high = self.soil_rule.thresholds()
            alerts += self._threshold("soil_moisture_critical", ev.variable, ev.value, ts,
                                      moderate, high, self.soil_rule.hysteresis, True)
        return alerts

    def flush(self) -> list[EdgeAlert]:
        """Evaluate the open slot (call at shutdown or at the end of a replay)."""
        if self._slot is None:
            return []
        alerts = self._close_slot(datetime.fromisoformat(self._slot))
        self._slot, self._vals = None, {}
        return alerts

    def slot_state(self) -> dict[str, Any]:
        """Small part of the state (the open slot) - persisted with every reading."""
        return {"slot": self._slot, "vals": dict(self._vals)}

    def state_dict(self) -> dict[str, Any]:
        """Episodes, thresholds and trailing history - persisted when :attr:`dirty`."""
        def dump(d: dict[str, _Episode]) -> dict[str, list[Any]]:
            return {k: [e.start, e.level, e.hours, e.tsum] for k, e in d.items()}
        return {"v": 2, "last_closed": self._last_closed, "spells": dump(self._spells),
                "windows": dump(self._windows), "thr": dump(self._thr), "hist": self._hist,
                "late": self.late_readings}

    def load_state(self, state: dict[str, Any] | None, slot: dict[str, Any] | None = None) -> None:
        """Restore from :meth:`state_dict` (+ :meth:`slot_state`)."""
        if state and state.get("v") == 2:
            def load(d: dict[str, list[Any]] | None) -> dict[str, _Episode]:
                return {k: _Episode(*v) for k, v in (d or {}).items()}
            self._last_closed = state.get("last_closed")
            self._spells, self._windows = load(state.get("spells")), load(state.get("windows"))
            self._thr = load(state.get("thr"))
            self._hist = [list(h) for h in state.get("hist") or []]
            self.late_readings = int(state.get("late", 0))
        if slot:
            self._slot = slot.get("slot")
            self._vals = {k: float(v) for k, v in (slot.get("vals") or {}).items()}
        self.dirty = False

    # ---- slots
    def _slot_update(self, variable: str, value: float, ts: datetime) -> list[EdgeAlert]:
        slot = _floor(ts, self.interval_minutes)
        alerts: list[EdgeAlert] = []
        if self._slot is not None:
            current = datetime.fromisoformat(self._slot)
            if slot < current:
                self.late_readings += 1
                return []
            if slot > current:
                alerts = self._close_slot(current)
                self._slot, self._vals = None, {}
        if self._slot is None:
            self._slot = _iso(slot)
        self._vals[variable] = value
        return alerts

    def _favourable(self, rule: InfectionRule, temp: float | None, wet: bool | None,
                    rh: float | None, rain: float) -> bool:
        if temp is None or not (rule.t_min <= temp <= rule.t_max):
            return False
        if rule.mode == "wet":
            return bool(wet)
        if rule.mode == "humid_dry":
            return rh is not None and rh >= rule.rh_min and rain < th.WET_PRECIP_MIN_MM
        # warm_humid: rain counts as saturated
        return (rh is not None and rh >= rule.rh_min) or rain >= th.WET_PRECIP_MIN_MM

    def _close_slot(self, slot: datetime) -> list[EdgeAlert]:
        self.dirty = True
        vals = self._vals
        if self._last_closed is not None:
            if slot - datetime.fromisoformat(self._last_closed) > timedelta(minutes=self.max_gap_minutes):
                self._spells.clear()                       # data gap: continuity unknown
        self._last_closed = _iso(slot)
        temp = vals.get("air_temperature")
        rh = vals.get("relative_humidity")
        rain = vals.get("precipitation", 0.0)
        if "leaf_wetness" in vals:
            wet: bool | None = vals["leaf_wetness"] >= 0.5
        elif rh is not None or "precipitation" in vals:   # contract proxy
            wet = (rh is not None and rh >= th.LEAF_WET_RH_MIN) or rain >= th.WET_PRECIP_MIN_MM
        else:
            wet = None
        step_h = self.interval_minutes / 60.0
        idx = int(slot.timestamp() // (self.interval_minutes * 60))
        flags = 0
        for i, rule in enumerate(self._rules):
            if self._favourable(rule, temp, wet, rh, rain):
                flags |= 1 << i
        if self._hist_slots:
            warm_rain = rain if (temp is not None and temp > th.SPLASH_MIN_TEMP_C) else 0.0
            self._hist.append([idx, flags, round(rain, 3), round(warm_rain, 3)])
            cutoff = idx - self._hist_slots
            while self._hist and self._hist[0][0] <= cutoff:
                self._hist.pop(0)
        slot_end = slot + timedelta(minutes=self.interval_minutes)
        alerts: list[EdgeAlert] = []
        for i, rule in enumerate(self._rules):
            fav = bool(flags >> i & 1)
            if rule.event == "spell":
                alerts += self._spell_step(rule, fav, temp, slot, slot_end, step_h)
            else:
                alerts += self._window_step(rule, i, idx, slot, slot_end, step_h)
        return alerts

    def _spell_step(self, rule: InfectionRule, fav: bool, temp: float | None, slot: datetime,
                    slot_end: datetime, step_h: float) -> list[EdgeAlert]:
        if not fav or temp is None:
            self._spells.pop(rule.disease, None)
            return []
        ep = self._spells.setdefault(rule.disease, _Episode(start=_iso(slot)))
        ep.hours = round(ep.hours + step_h, 6)
        ep.tsum += temp * step_h
        need = rule.required_hours(ep.tsum / ep.hours)
        level = ("high" if ep.hours >= rule.high_factor * need - 1e-9
                 else "moderate" if ep.hours >= need - 1e-9 else None)
        if _LEVEL_RANK[level] > _LEVEL_RANK[ep.level]:
            ep.level = level
            return [make_alert(self.device_id, "infection_conditions", rule.disease, level, slot_end,
                               datetime.fromisoformat(ep.start))]
        return []

    def _window_step(self, rule: InfectionRule, bit: int, idx: int, slot: datetime, slot_end: datetime,
                     step_h: float) -> list[EdgeAlert]:
        lo = idx - int(rule.window_hours * 60 / self.interval_minutes)
        rows = [h for h in self._hist if h[0] > lo]
        fav_h = sum(step_h for h in rows if int(h[1]) >> bit & 1)
        ok = fav_h >= rule.min_hours - 1e-9
        if ok and rule.splash_mm is not None:
            ok = sum(h[3] for h in rows) >= rule.splash_mm
        if ok and rule.max_rain_mm is not None:
            ok = sum(h[2] for h in rows) < rule.max_rain_mm
        if not ok:
            self._windows.pop(rule.disease, None)
            return []
        ep = self._windows.setdefault(rule.disease, _Episode(start=_iso(slot)))
        ep.hours = fav_h
        level = "high" if fav_h >= rule.high_factor * rule.min_hours - 1e-9 else "moderate"
        if _LEVEL_RANK[level] > _LEVEL_RANK[ep.level]:
            ep.level = level
            return [make_alert(self.device_id, "infection_conditions", rule.disease, level, slot_end,
                               datetime.fromisoformat(ep.start))]
        return []

    # ---- thresholds with hysteresis
    def _threshold(self, kind: str, target: str | None, x: float, ts: datetime, moderate: float,
                   high: float, hysteresis: float, below: bool) -> list[EdgeAlert]:
        key = f"{kind}:{target or ''}"
        ep = self._thr.get(key)
        hit_high = x <= high if below else x >= high
        hit_mod = x <= moderate if below else x >= moderate
        cleared = x > moderate + hysteresis if below else x < moderate - hysteresis
        if ep is not None and cleared:
            del self._thr[key]
            self.dirty = True
            return []
        level = "high" if hit_high else "moderate" if hit_mod else None
        if level is None:
            return []
        if ep is None:
            ep = self._thr[key] = _Episode(start=_iso(ts))
            self.dirty = True
        if _LEVEL_RANK[level] > _LEVEL_RANK[ep.level]:
            ep.level = level
            self.dirty = True
            return [make_alert(self.device_id, kind, target, level, ts, datetime.fromisoformat(ep.start))]
        return []


def evaluate_events(events: Iterable[EdgeEvent], device_id: str | None = None, *,
                    crop: str | None = None, interval_minutes: int = 15,
                    infection_rules: Sequence[InfectionRule] | None = None) -> list[EdgeAlert]:
    """Run the local rules over a batch of events (e.g. in the cloud after sync).

    Events are processed per device in ``seq`` order - the order in which the edge node ingested them
    (``seq`` is monotonic per device) - and the last slot is flushed. A reading that arrived late for
    an already closed slot is therefore skipped exactly as on the edge (``late_readings``), and because
    alert ids are deterministic the result equals the alerts the edge node raised locally.
    """
    by_device: dict[str, list[EdgeEvent]] = {}
    for ev in events:
        if device_id is None or ev.device_id == device_id:
            by_device.setdefault(ev.device_id, []).append(ev)
    out: list[EdgeAlert] = []
    for dev, evs in by_device.items():
        engine = RuleEngine(dev, crop=crop, interval_minutes=interval_minutes,
                            infection_rules=infection_rules)
        for ev in sorted(evs, key=lambda e: e.seq):
            out += engine.update(ev)
        out += engine.flush()
    return out
