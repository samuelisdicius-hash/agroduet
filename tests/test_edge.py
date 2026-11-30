# SPDX-License-Identifier: Apache-2.0
"""Tests for the edge tier: ring buffer, local rules, transports, node sync and outage scenarios.

All tests run offline. The MQTT broker test uses an in-process ``amqtt`` broker on 127.0.0.1 and
is skipped when ``amqtt`` is not installed; the HTTP round-trip test uses a stdlib HTTP server on
127.0.0.1.
"""
from __future__ import annotations

import asyncio
import gzip
import json
import math
import socket
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import paho.mqtt.client as mqtt
import pandas as pd
import pytest
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode

from agroduet.edge.buffer import RingBuffer
from agroduet.edge.node import EdgeNode
from agroduet.edge.node import main as node_main
from agroduet.edge.rules import (DEFAULT_INFECTION_RULES, RuleEngine, SoilMoistureRule, evaluate_events,
                                 make_alert, normalize_reading)
from agroduet.edge.simulate import (SensorStream, SimClock, SimulationConfig, load_hourly_csv,
                                    payload_sizes, run_simulation)
from agroduet.edge.transport import (FlakyTransport, HttpTransport, MemoryTransport, MqttTransport,
                                     TransportError, TransportRejected, TransportUnavailable,
                                     decode_events, encode_events)
from agroduet import config
from agroduet.models import EdgeEvent

UTC = timezone.utc
T0 = datetime(2024, 5, 20, tzinfo=UTC)
ROOT = Path(__file__).resolve().parent.parent


def ev(seq: int, device: str = "dev-1", variable: str = "air_temperature", value: float = 12.0,
       ts: datetime | None = None, unit: str = "degC") -> EdgeEvent:
    return EdgeEvent(event_id=str(uuid.uuid4()), device_id=device, seq=seq,
                     ts=ts or T0 + timedelta(minutes=15 * seq), variable=variable, value=value, unit=unit)


# ================================================================================ ring buffer
def test_buffer_peek_is_non_destructive_and_ack_removes_fifo(tmp_path: Path) -> None:
    with RingBuffer(tmp_path / "b.sqlite", capacity=100) as buf:
        events = [ev(i) for i in range(1, 11)]
        for e in events:
            buf.append(e)
        assert len(buf) == 10
        batch = buf.peek_batch(4)
        assert [e.seq for e in batch] == [1, 2, 3, 4]
        assert buf.peek_batch(4) == batch          # at-least-once: still there until acked
        assert len(buf) == 10
        assert buf.ack([e.event_id for e in batch]) == 4
        assert [e.seq for e in buf.peek_batch(100)] == list(range(5, 11))
        assert buf.oldest_ts == events[4].ts and buf.newest_ts == events[-1].ts
        assert buf.journal_mode == "wal"


def test_buffer_persists_across_reopen(tmp_path: Path) -> None:
    path = tmp_path / "b.sqlite"
    events = [ev(i) for i in range(1, 9)]
    with RingBuffer(path, capacity=5) as buf:
        for e in events:
            buf.append(e)                           # 8 into capacity 5 -> seq 1..3 dropped
        assert buf.ack([events[3].event_id]) == 1   # seq 4 delivered
        buf.set_state("rules:x", {"a": [1, 2]})
    with RingBuffer(path, capacity=5) as buf:       # "process restart"
        assert len(buf) == 4
        assert buf.dropped == 3
        assert [e.seq for e in buf.peek_batch(10)] == [5, 6, 7, 8]
        assert buf.peek_batch(10)[0] == events[4]   # exact round trip of the stored event
        assert buf.last_seq("dev-1") == 8
        assert buf.get_state("rules:x") == {"a": [1, 2]}
        s = buf.stats()
        assert s["appended_total"] == s["acked_total"] + s["pending"] + s["dropped"] == 8


def test_buffer_capacity_drops_oldest_and_counts(tmp_path: Path) -> None:
    path = tmp_path / "cap.sqlite"
    events = [ev(i) for i in range(1, 26)]
    with RingBuffer(path, capacity=10) as buf:
        buf.append_many(events[:5])
        for e in events[5:]:
            buf.append(e)
        assert len(buf) == 10 and buf.dropped == 15
        assert [e.seq for e in buf.peek_batch(50)] == list(range(16, 26))   # newest kept
    with RingBuffer(path, capacity=4) as buf:       # smaller capacity enforced on reopen
        assert len(buf) == 4 and buf.dropped == 21
        assert [e.seq for e in buf.peek_batch(50)] == [22, 23, 24, 25]


def test_buffer_append_and_ack_are_idempotent(tmp_path: Path) -> None:
    with RingBuffer(tmp_path / "i.sqlite") as buf:
        e = ev(1)
        buf.append(e)
        buf.append(e)                               # re-append of the same event_id
        assert len(buf) == 1
        assert buf.stats()["duplicate_appends"] == 1
        assert buf.ack([e.event_id, e.event_id]) == 1
        assert buf.ack([e.event_id]) == 0           # second ack: nothing left to delete
        assert buf.ack([str(uuid.uuid4())]) == 0
        assert len(buf) == 0 and buf.oldest_ts is None


def test_buffer_survives_hard_kill_of_writer_process(tmp_path: Path) -> None:
    """A writer process killed without close() loses no committed event (WAL, app crash)."""
    path = tmp_path / "crash.sqlite"
    code = (
        "import sys, os, uuid\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        "from datetime import datetime, timedelta, timezone\n"
        "from agroduet.edge.buffer import RingBuffer\n"
        "from agroduet.models import EdgeEvent\n"
        f"buf = RingBuffer({str(path)!r})\n"
        "t0 = datetime(2024, 5, 20, tzinfo=timezone.utc)\n"
        "for i in range(1, 201):\n"
        "    buf.append(EdgeEvent(event_id=str(uuid.uuid4()), device_id='dev-k', seq=i,\n"
        "        ts=t0 + timedelta(minutes=15 * i), variable='air_temperature', value=1.0, unit='degC'))\n"
        "os._exit(9)\n"   # no close, no checkpoint, no atexit handlers
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=120)
    assert proc.returncode == 9, proc.stderr.decode(errors="replace")
    with RingBuffer(path) as buf:
        assert len(buf) == 200
        assert buf.last_seq("dev-k") == 200
        assert [e.seq for e in buf.peek_batch(1000)] == list(range(1, 201))


def test_buffer_local_alert_store(tmp_path: Path) -> None:
    with RingBuffer(tmp_path / "a.sqlite", max_alerts=3) as buf:
        alerts = [make_alert("dev-1", "frost", None, "moderate", T0 + timedelta(hours=i),
                             T0 + timedelta(hours=i)) for i in range(5)]
        assert buf.record_alerts(alerts) == 5
        assert buf.record_alerts(alerts[-1:]) == 0          # idempotent on alert_id
        recent = buf.recent_alerts("dev-1")
        assert [a.alert_id for a in recent] == [a.alert_id for a in reversed(alerts[-3:])]


# ================================================================================ local rules
def test_normalize_reading_units_and_qc() -> None:
    assert normalize_reading("air_temperature", 285.15, "K") == pytest.approx((12.0, "degC", "ok"))
    assert normalize_reading("air_temperature", 12.5, "°C") == (12.5, "degC", "ok")
    assert normalize_reading("soil_moisture_10cm", 25.0, "%") == (0.25, "m3 m-3", "ok")
    assert normalize_reading("leaf_wetness", 50, "%") == (0.5, "1", "ok")
    assert normalize_reading("air_pressure", 100.3, "kPa") == pytest.approx((1003.0, "hPa", "ok"))
    assert normalize_reading("relative_humidity", 130.0, "%")[2] == "bad"
    assert normalize_reading("wind_speed", 3.0, "knots") == (3.0, "knots", "suspect")
    with pytest.raises(ValueError):
        normalize_reading("air_temperature", float("nan"), "degC")
    with pytest.raises(ValueError):
        normalize_reading("dew_point", 3.0, "degC")


def _feed(engine: RuleEngine, start: datetime, hours: float, temp: float, lw: float | None = None,
          rh: float | None = None, rain: dict[int, float] | None = None, device: str = "d") -> list:
    """Feed 15-min slots of air temperature + leaf wetness / RH / rain into a rule engine."""
    alerts = []
    for k in range(int(round(hours * 4))):
        ts = start + timedelta(minutes=15 * k)
        readings = [("air_temperature", temp, "degC")]
        if lw is not None:
            readings.append(("leaf_wetness", lw, "1"))
        if rh is not None:
            readings.append(("relative_humidity", rh, "%"))
        if rain is not None:
            readings.append(("precipitation", rain.get(k, 0.0), "mm"))
        for var, value, unit in readings:
            alerts += engine.update(EdgeEvent(event_id=str(uuid.uuid4()), device_id=device, seq=0, ts=ts,
                                              variable=var, value=value, unit=unit))
    return alerts


def _slot_ceil(hours: float) -> timedelta:
    return timedelta(minutes=15 * math.ceil(hours * 4 - 1e-9))


def test_infection_rules_come_from_the_disease_module() -> None:
    """Edge and cloud share thresholds: rules are built from the thresholds of the disease rules (B2)."""
    from agroduet.disease import rules as dr

    eng = RuleEngine("d", crop="winter_wheat")
    assert eng.rules_source == ["agroduet.disease.thresholds"]
    by_name = {r.disease: r for r in eng.rules}
    assert set(by_name) == set(dr.DISEASES_BY_CROP["winter_wheat"])
    for name in ("yellow_rust", "brown_rust"):
        assert by_name[name].spell_need == dr.RULES[name].spell_need
        for t in (6.0, 8.0, 10.0, 14.0):
            assert by_name[name].required_hours(t) == dr.required_hours(dr.RULES[name], t)
    barley = {r.disease for r in RuleEngine("d", crop="winter_barley").rules}
    assert "net_blotch" in barley and "septoria_tritici" not in barley


# Values of the shared infection thresholds in v0.1.0 (agroduet.disease.rules before D6): the move into
# the dependency-free module must not change any number.
# disease: (hour_mode, event_mode, t_min, t_max, rh_min, spell_need, tau_days, lookback_days,
#           fav_window_days, fav_sat_hours, rain_sat, weights, gs_windows)
V010_RULES = {
    "septoria_tritici": ("wet", "splash_wet_window", 6.5, 25.0, 90.0, (), 10.0, 28, 7, 72.0, 3.0, (0.6, 0.25, 0.15),
                         ((0, 29, 0.3), (30, 39, 0.8), (40, 75, 1.0), (76, 83, 0.5), (84, 99, 0.0))),
    "yellow_rust": ("wet", "wet_spell", 5.0, 12.0, 90.0, ((5.0, 16.0), (8.0, 6.0), (12.0, 16.0)), 7.0, 21, 7, 36.0,
                    3.0, (0.65, 0.35, 0.0), ((0, 29, 0.5), (30, 69, 1.0), (70, 77, 0.5), (78, 99, 0.0))),
    "brown_rust": ("wet", "wet_spell", 5.0, 25.0, 90.0,
                   ((5.0, 16.0), (10.0, 12.0), (15.0, 6.0), (20.0, 4.0), (25.0, 16.0)), 7.0, 21, 7, 36.0, 3.0,
                   (0.65, 0.35, 0.0), ((0, 29, 0.2), (30, 37, 0.6), (38, 75, 1.0), (76, 83, 0.4), (84, 99, 0.0))),
    "powdery_mildew": ("humid_dry", "humid_day", 10.0, 22.0, 85.0, (), 7.0, 21, 7, 28.0, 3.0, (0.6, 0.4, 0.0),
                       ((0, 20, 0.2), (21, 29, 0.5), (30, 61, 1.0), (62, 75, 0.5), (76, 99, 0.0))),
    "fusarium_head_blight": ("warm_humid", "fhb_window", 15.0, 30.0, 90.0, (), 5.0, 14, 10, 72.0, 24.0,
                             (0.3, 0.4, 0.3), ((0, 54, 0.0), (55, 59, 0.5), (60, 69, 1.0), (70, 71, 0.5),
                                               (72, 99, 0.0))),
    "net_blotch": ("wet", "wet_spell", 8.0, 33.0, 90.0, ((8.0, 30.0), (15.0, 10.0), (25.0, 10.0), (33.0, 30.0)),
                   7.0, 21, 7, 48.0, 3.0, (0.6, 0.25, 0.15),
                   ((0, 20, 0.3), (21, 29, 0.6), (30, 69, 1.0), (70, 77, 0.5), (78, 99, 0.0))),
}
# Edge triggers of v0.1.0 (built from agroduet.disease.rules before D6), without their ``source`` label:
# disease: (mode, t_min, t_max, event, min_hours, window_hours, rh_min, splash_mm, splash_temp, max_rain_mm,
#           crops, high_factor)
V010_EDGE_RULES = {
    "septoria_tritici": ("wet", 6.5, 25.0, "window", 24.0, 48.0, 90.0, 1.0, 6.5, None, ("winter_wheat",), 1.5),
    "yellow_rust": ("wet", 5.0, 12.0, "spell", 0.0, 0.0, 90.0, None, 6.5, None,
                    ("winter_wheat", "winter_barley", "spring_barley"), 2.0),
    "brown_rust": ("wet", 5.0, 25.0, "spell", 0.0, 0.0, 90.0, None, 6.5, None,
                   ("winter_wheat", "winter_barley", "spring_barley"), 2.0),
    "powdery_mildew": ("humid_dry", 10.0, 22.0, "window", 6.0, 24.0, 85.0, None, 6.5, 5.0,
                       ("winter_wheat", "winter_barley", "spring_barley"), 1.5),
    "fusarium_head_blight": ("warm_humid", 10.0, 30.0, "window", 40.0, 72.0, 95.0, None, 6.5, None,
                             ("winter_wheat",), 1.5),
    "net_blotch": ("wet", 8.0, 33.0, "spell", 0.0, 0.0, 90.0, None, 6.5, None, ("winter_barley", "spring_barley"),
                   2.0),
}


def test_edge_and_cloud_share_the_same_unchanged_thresholds() -> None:
    """Regression D6: the thresholds live in the dependency-free agroduet.disease.thresholds module; the
    cloud rules (agroduet.disease.rules) and the edge node use the same objects, with the v0.1.0 values."""
    import numpy as np

    from agroduet.disease import rules as dr
    from agroduet.disease import thresholds as th
    from agroduet.edge import rules as er

    # one source: the cloud module re-exports the shared objects
    for name in ("RULES", "DISEASES_BY_CROP", "LEVEL_THRESHOLDS", "SPLASH_MIN_MM", "SPLASH_MIN_TEMP_C",
                 "DiseaseRule"):
        assert getattr(dr, name) is getattr(th, name), name
    # values unchanged
    got = {n: (r.hour_mode, r.event_mode, r.t_min, r.t_max, r.rh_min, r.spell_need, r.tau_days, r.lookback_days,
               r.fav_window_days, r.fav_sat_hours, r.rain_sat, r.weights, r.gs_windows) for n, r in th.RULES.items()}
    assert got == V010_RULES
    assert th.DISEASES_BY_CROP == {
        "winter_wheat": ["septoria_tritici", "yellow_rust", "brown_rust", "powdery_mildew", "fusarium_head_blight"],
        "winter_barley": ["net_blotch", "yellow_rust", "brown_rust", "powdery_mildew"],
        "spring_barley": ["net_blotch", "yellow_rust", "brown_rust", "powdery_mildew"], "grain_maize": []}
    assert (th.LEVEL_THRESHOLDS, th.SPLASH_MIN_MM, th.SPLASH_MIN_TEMP_C) == ((0.35, 0.65), 1.0, 6.5)
    assert (th.LEAF_WET_RH_MIN, th.WET_PRECIP_MIN_MM) == (90.0, 0.1)
    assert (th.SEPTORIA_WET_HOURS_MIN, th.SEPTORIA_WET_WINDOW_HOURS, th.SEPTORIA_EVENT_DAY_WET_HOURS) == (24.0, 48, 12.0)
    assert (th.MILDEW_HUMID_HOURS_MIN, th.MILDEW_RAIN_MAX_MM, th.MILDEW_WINDOW_HOURS) == (6.0, 5.0, 24)
    assert (th.FHB_EVENT_T_MIN, th.FHB_EVENT_T_MAX, th.FHB_RH_MIN, th.FHB_SATURATED_HOURS_MIN, th.FHB_WINDOW_HOURS,
            th.FHB_EVENT_DAY_HOURS) == (10.0, 30.0, 95.0, 40.0, 72, 12.0)
    # the edge triggers built from them are the v0.1.0 triggers
    edge = {r.disease: (r.mode, r.t_min, r.t_max, r.event, r.min_hours, r.window_hours, r.rh_min, r.splash_mm,
                        r.splash_temp, r.max_rain_mm, r.crops, r.high_factor) for r in er.load_infection_rules()}
    assert edge == V010_EDGE_RULES
    assert {r.source for r in er.load_infection_rules()} == {er.SHARED_RULES_SOURCE}
    # the edge's numpy-free interpolation gives exactly the cloud's numpy.interp values
    temps = np.round(np.arange(-5.0, 40.0, 0.01), 2)
    by_name = {r.disease: r for r in er.load_infection_rules()}
    for name in ("yellow_rust", "brown_rust", "net_blotch"):
        cloud = [dr.required_hours(th.RULES[name], float(t)) for t in temps]
        assert [by_name[name].required_hours(float(t)) for t in temps] == cloud, name
        assert [th.interp_hours(th.RULES[name].spell_need, float(t)) for t in temps] == cloud, name


def test_edge_package_runs_without_pandas_or_numpy(tmp_path: Path) -> None:
    """Regression D6: the edge rule engine imported agroduet.disease.rules and thereby pandas (97 MiB RSS
    on the lab laptop, T6). In a fresh interpreter, importing the edge package and running a node with
    its rule engine must load neither pandas nor numpy."""
    code = (
        "import json, sys\n"
        "from datetime import datetime, timezone\n"
        "import agroduet.edge as edge\n"
        "from agroduet.edge import EdgeNode, HttpTransport, MemoryTransport, MqttTransport, RingBuffer, RuleEngine\n"
        "buf = RingBuffer(sys.argv[1])\n"
        "node = EdgeNode('dev-x', buf, MemoryTransport(), 51.8, 11.7, crop='winter_wheat')\n"
        "t = datetime(2024, 5, 20, tzinfo=timezone.utc)\n"
        "node.ingest('air_temperature', 8.0, 'degC', t)\n"
        "node.ingest('leaf_wetness', 1.0, '1', t)\n"
        "sent = node.sync()['sent']\n"
        "RuleEngine('dev-y', crop='winter_barley')\n"
        "buf.close()\n"
        "print(json.dumps({'sent': sent, 'source': node.rules.rules_source,\n"
        "                  'heavy': sorted(m for m in ('pandas', 'numpy', 'scipy') if m in sys.modules)}))\n"
    )
    proc = subprocess.run([sys.executable, "-c", code, str(tmp_path / "edge.sqlite")], cwd=ROOT,
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["heavy"] == [], f"edge process loaded {out['heavy']}"
    assert out["sent"] == 2 and out["source"] == ["agroduet.disease.thresholds"]


def test_wet_spell_uses_temperature_dependent_duration() -> None:
    eng = RuleEngine("d", crop="winter_wheat")
    need = {r.disease: r.required_hours(10.0) for r in eng.rules if r.event == "spell"}
    hours = max(h for h in need.values() if math.isfinite(h)) + 0.5
    alerts = _feed(eng, T0, hours, temp=10.0, lw=1.0)
    got = {(a.target, a.level): a.ts for a in alerts}
    for disease, h in need.items():
        if math.isfinite(h):
            assert got[(disease, "moderate")] == T0 + _slot_ceil(h)
    assert all(a.kind == "infection_conditions" and a.triggered_locally for a in alerts)
    assert {a.target for a in alerts} == {d for d, h in need.items() if math.isfinite(h)}


def test_infection_needs_temperature_window_and_uninterrupted_wetness() -> None:
    cold = RuleEngine("d", crop="winter_wheat")
    assert _feed(cold, T0, 30, temp=3.0, lw=1.0) == []                  # below every window
    need = next(r for r in cold.rules if r.disease == "yellow_rust").required_hours(8.0)
    half = math.floor(need * 4 - 1) / 4                                  # just below the requirement
    broken = RuleEngine("d", crop="winter_wheat")
    alerts = (_feed(broken, T0, half, 8.0, lw=1.0) + _feed(broken, T0 + timedelta(hours=half), 0.25, 8.0, lw=0.0)
              + _feed(broken, T0 + timedelta(hours=half + 0.25), half, 8.0, lw=1.0))
    assert [a for a in alerts + broken.flush() if a.target == "yellow_rust"] == []
    gap = RuleEngine("d", crop="winter_wheat")
    alerts = _feed(gap, T0, half, 8.0, lw=1.0) + _feed(gap, T0 + timedelta(hours=half + 2), half, 8.0, lw=1.0)
    assert [a for a in alerts + gap.flush() if a.target == "yellow_rust"] == []   # 2 h data gap


def test_rh_proxy_is_used_without_leaf_wetness_sensor() -> None:
    eng = RuleEngine("d", crop="winter_wheat")
    need = next(r for r in eng.rules if r.disease == "yellow_rust").required_hours(8.0)
    alerts = _feed(eng, T0, need + 0.25, temp=8.0, rh=95.0)
    assert [(a.target, a.level, a.ts) for a in alerts] == [("yellow_rust", "moderate", T0 + _slot_ceil(need))]


def test_septoria_trailing_window_needs_rain_splash_and_survives_state_reload() -> None:
    eng = RuleEngine("d", crop="winter_wheat")
    sept = next(r for r in eng.rules if r.disease == "septoria_tritici")
    if sept.event != "window":
        pytest.skip("disease module not available: fallback spell rule active")
    dry = RuleEngine("d", crop="winter_wheat")
    assert [a for a in _feed(dry, T0, 30, 12.0, lw=1.0, rain={}) if a.target == "septoria_tritici"] == []
    rain = {4: 2.0}                                                      # 2 mm at 12 degC in slot 4
    first = _feed(eng, T0, 20, 12.0, lw=1.0, rain=rain)
    clone = RuleEngine("d", crop="winter_wheat")                         # JSON state round trip
    clone.load_state(json.loads(json.dumps(eng.state_dict())), json.loads(json.dumps(eng.slot_state())))
    second = _feed(clone, T0 + timedelta(hours=20), 17, 12.0, lw=1.0, rain={})
    got = [(a.level, a.ts) for a in first + second if a.target == "septoria_tritici"]
    assert got == [("moderate", T0 + timedelta(hours=sept.min_hours)),
                   ("high", T0 + timedelta(hours=sept.high_factor * sept.min_hours))]


def test_fallback_heuristic_rules_when_disease_module_is_absent() -> None:
    eng = RuleEngine("d", crop="winter_wheat", infection_rules=DEFAULT_INFECTION_RULES)
    alerts = _feed(eng, T0, 13, temp=10.0, lw=1.0) + _feed(eng, T0 + timedelta(hours=13), 1, 10.0, lw=0.0)
    assert [(a.target, a.level, a.ts) for a in alerts] == [
        ("yellow_rust", "moderate", T0 + timedelta(hours=6)),
        ("septoria_tritici", "moderate", T0 + timedelta(hours=12)),
        ("yellow_rust", "high", T0 + timedelta(hours=12)),
    ]
    assert eng.rules_source == ["edge-default-heuristic"]


def test_frost_hysteresis_and_escalation() -> None:
    eng = RuleEngine("d")
    temps = [1.0, -0.5, 0.5, -0.2, -2.5, -3.0, 1.5, -0.1]
    alerts = []
    for i, t in enumerate(temps):
        alerts += eng.update(EdgeEvent(event_id=str(uuid.uuid4()), device_id="d", seq=i,
                                       ts=T0 + timedelta(minutes=15 * i), variable="air_temperature",
                                       value=t, unit="degC"))
    frost = [(a.level, a.ts) for a in alerts if a.kind == "frost"]
    assert frost == [("moderate", T0 + timedelta(minutes=15)), ("high", T0 + timedelta(minutes=60)),
                     ("moderate", T0 + timedelta(minutes=105))]
    assert len({a.alert_id for a in alerts}) == 3


def test_soil_moisture_threshold_follows_fao56_raw() -> None:
    rule = SoilMoistureRule()
    moderate, high = rule.thresholds()
    assert moderate == pytest.approx(0.34 - 0.55 * 0.20)   # FC - p * TAW = 0.23
    assert high == pytest.approx(0.34 - 0.80 * 0.20)       # 0.18
    eng = RuleEngine("d")
    seq = [0.25, 0.225, 0.17, 0.235, 0.245, 0.22]
    alerts = []
    for i, v in enumerate(seq):
        alerts += eng.update(EdgeEvent(event_id=str(uuid.uuid4()), device_id="d", seq=i,
                                       ts=T0 + timedelta(hours=i), variable="soil_moisture_30cm",
                                       value=v, unit="m3 m-3"))
    assert [(a.kind, a.target, a.level) for a in alerts] == [
        ("soil_moisture_critical", "soil_moisture_30cm", "moderate"),
        ("soil_moisture_critical", "soil_moisture_30cm", "high"),
        ("soil_moisture_critical", "soil_moisture_30cm", "moderate"),   # new episode after recovery
    ]


def test_heat_stress_and_bad_qc_ignored() -> None:
    eng = RuleEngine("d")
    hot = EdgeEvent(event_id=str(uuid.uuid4()), device_id="d", seq=1, ts=T0, variable="air_temperature",
                    value=35.0, unit="degC")
    assert [(a.kind, a.level) for a in eng.update(hot)] == [("heat_stress", "high")]
    bad = hot.model_copy(update={"event_id": str(uuid.uuid4()), "value": -10.0, "qc": "bad"})
    assert eng.update(bad) == []


# ================================================================================ node
def test_ingest_creates_uuid4_events_with_persistent_seq(tmp_path: Path) -> None:
    path = tmp_path / "n.sqlite"
    with RingBuffer(path) as buf:
        node = EdgeNode("dev-1", buf, None, lat=51.812, lon=11.707)
        for i in range(3):
            node.ingest("air_temperature", 285.15 + i, "K", T0 + timedelta(minutes=15 * i))
        events = buf.peek_batch(10)
        assert [e.seq for e in events] == [1, 2, 3]
        assert all(uuid.UUID(e.event_id).version == 4 for e in events)
        assert events[0].value == pytest.approx(12.0) and events[0].unit == "degC"
        assert events[0].lat == 51.812 and events[0].ts.tzinfo is not None
    with RingBuffer(path) as buf:                     # restart: seq continues
        node = EdgeNode("dev-1", buf, None)
        node.ingest("air_temperature", 12.0, "degC", T0 + timedelta(hours=1))
        assert [e.seq for e in buf.peek_batch(10)] == [1, 2, 3, 4]


def test_ingest_rejects_invalid_readings_without_side_effects(tmp_path: Path) -> None:
    with RingBuffer(tmp_path / "n.sqlite") as buf:
        node = EdgeNode("dev-1", buf, None)
        with pytest.raises(ValueError):
            node.ingest("air_temperature", float("inf"), "degC", T0)
        with pytest.raises(ValueError):
            node.ingest("battery_voltage", 3.7, "V", T0)
        assert len(buf) == 0 and node.seq == 0


def test_offline_node_raises_and_stores_local_alerts(tmp_path: Path) -> None:
    with RingBuffer(tmp_path / "n.sqlite") as buf:
        node = EdgeNode("dev-1", buf, transport=None)
        alerts = node.ingest("air_temperature", -3.0, "degC", T0)
        assert [(a.kind, a.level) for a in alerts] == [("frost", "high")]
        assert [a.alert_id for a in node.alerts()] == [alerts[0].alert_id]
        res = node.sync()
        assert res["skipped"] and not res["online"] and res["pending"] == 1


class _AlwaysDown:
    def __init__(self) -> None:
        self.calls = 0

    def send(self, events):  # noqa: ANN001
        self.calls += 1
        raise TransportUnavailable("down")


def test_sync_uses_exponential_backoff_and_recovers(tmp_path: Path) -> None:
    clock = SimClock(T0)
    down = _AlwaysDown()
    with RingBuffer(tmp_path / "n.sqlite") as buf:
        node = EdgeNode("dev-1", buf, down, clock=clock, backoff_base_s=2.0, backoff_max_s=300.0,
                        backoff_jitter=0.0)
        node.ingest("air_temperature", 10.0, "degC", T0)
        delays = []
        for _ in range(10):
            res = node.sync()
            assert not res["skipped"] and res["error"] and not res["online"]
            delays.append(res["retry_in_s"])
            clock.advance(res["retry_in_s"] / 2)
            assert node.sync()["skipped"]                    # still inside the backoff window
            clock.advance(res["retry_in_s"] / 2)
        assert delays == [2, 4, 8, 16, 32, 64, 128, 256, 300, 300]
        assert down.calls == 10
        sink = MemoryTransport()
        node.transport = sink
        res = node.sync()
        assert res["online"] and res["sent"] == 1 and res["pending"] == 0
        node.transport = down
        node.ingest("air_temperature", 10.0, "degC", T0 + timedelta(minutes=15))
        assert node.sync()["retry_in_s"] == 2                # failure counter was reset


class _HalfConfirm:
    def send(self, events):  # noqa: ANN001
        return [e.event_id for e in events[: len(events) // 2]]


def test_partial_confirmation_acks_only_confirmed_events(tmp_path: Path) -> None:
    with RingBuffer(tmp_path / "n.sqlite") as buf:
        node = EdgeNode("dev-1", buf, _HalfConfirm(), backoff_jitter=0.0)
        for i in range(10):
            node.ingest("air_temperature", 10.0, "degC", T0 + timedelta(minutes=15 * i))
        res = node.sync()
        assert res["sent"] == 5 and res["pending"] == 5 and res["error"]
        assert [e.seq for e in buf.peek_batch(10)] == [6, 7, 8, 9, 10]


class _LossyUplink:
    """Test double: unreachable while ``down`` is set; otherwise every second delivered batch loses its
    acknowledgement (the receiver stored it, the node must send it again)."""

    def __init__(self) -> None:
        self.down = True
        self.sink = MemoryTransport()
        self.delivered = 0

    def send(self, events):  # noqa: ANN001
        if self.down:
            raise TransportUnavailable("down")
        confirmed = self.sink.send(events)
        self.delivered += 1
        if self.delivered % 2 == 0:
            raise TransportUnavailable("acknowledgement lost")
        return confirmed


def test_backoff_restarts_at_base_when_a_failed_call_made_progress(tmp_path: Path) -> None:
    """Regression D5: after a long outage the back-off sat at its 300 s cap, and a call whose LAST batch
    lost its acknowledgement counted as a plain failure although its earlier batches were acknowledged,
    so the cap stayed: with lost acknowledgements the backlog drained at one batch per 300 s. A call
    that made progress now restarts the back-off at its base; calls without progress still back off."""
    clock = SimClock(T0)
    up = _LossyUplink()
    with RingBuffer(tmp_path / "d5.sqlite") as buf:
        node = EdgeNode("dev-1", buf, up, batch_size=10, clock=clock, backoff_base_s=2.0, backoff_max_s=300.0,
                        backoff_jitter=0.0)
        for i in range(100):
            node.ingest("air_temperature", 10.0, "degC", T0 + timedelta(minutes=15 * i))
        delays = []
        for _ in range(10):                                   # long outage: back-off grows to the cap
            res = node.sync()
            assert res["sent"] == 0 and res["error"]
            delays.append(res["retry_in_s"])
            clock.advance(res["retry_in_s"])
        assert delays[-2:] == [300, 300]
        up.down = False                                        # uplink back, but acknowledgements get lost
        res = node.sync()
        assert res["sent"] == 10 and "acknowledgement lost" in res["error"]
        assert res["retry_in_s"] == 2                         # progress: back to the base (was 300 s)
        clock.advance(res["retry_in_s"])
        up.down = True                                         # a call without progress backs off again
        res = node.sync()
        assert res["sent"] == 0 and res["retry_in_s"] == 4
        clock.advance(res["retry_in_s"])
        up.down = False
        waited, calls = 0.0, 0
        while len(buf):
            res = node.sync()
            calls += 1
            assert not res["skipped"] and res["sent"] == 10
            if res["retry_in_s"] is not None:
                assert res["retry_in_s"] == 2
                waited += res["retry_in_s"]
                clock.advance(res["retry_in_s"])
            assert calls < 20
        assert res["online"] and res["error"] is None and res["pending"] == 0
        assert waited <= 2 * calls                            # simulated drain time: seconds, not 300 s per batch
    assert len(up.sink.events) == 100 and up.sink.duplicates > 0
    assert sorted(e.seq for e in up.sink.events.values()) == list(range(1, 101))


def test_rule_state_survives_restart(tmp_path: Path) -> None:
    """A wet spell that began before a restart still triggers after exactly 6 wet hours."""
    path = tmp_path / "r.sqlite"

    def feed(node: EdgeNode, start: datetime, hours: float) -> list:
        out = []
        for k in range(int(round(hours * 4))):
            ts = start + timedelta(minutes=15 * k)
            out += node.ingest("air_temperature", 8.0, "degC", ts)
            out += node.ingest("leaf_wetness", 1.0, "1", ts)
        return out

    need = next(r for r in RuleEngine("x", crop="winter_wheat").rules
                if r.disease == "yellow_rust").required_hours(8.0)
    before = math.floor(need * 4 * 2 / 3) / 4                         # restart inside the wet spell
    with RingBuffer(path) as buf:
        assert feed(EdgeNode("dev-1", buf, None, crop="winter_wheat"), T0, before) == []
    with RingBuffer(path) as buf:
        node = EdgeNode("dev-1", buf, None, crop="winter_wheat")
        alerts = feed(node, T0 + timedelta(hours=before), need - before + 0.25)
    assert [(a.target, a.ts) for a in alerts] == [("yellow_rust", T0 + _slot_ceil(need))]


# ================================================================================ transports
class FakeEdgeApi:
    """httpx.MockTransport handler implementing POST /api/v1/edge/events (idempotent)."""

    def __init__(self) -> None:
        self.store: dict[str, EdgeEvent] = {}
        self.requests: list[httpx.Request] = []
        self.status = 200

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status, json={"detail": "x"})
        body = request.content
        if request.headers.get("content-encoding") == "gzip":
            body = gzip.decompress(body)
        events = decode_events(body)
        new = [e for e in events if e.event_id not in self.store]
        for e in new:
            self.store[e.event_id] = e
        return httpx.Response(200, json={"accepted": len(new), "duplicates": len(events) - len(new)})


@pytest.mark.parametrize("use_gzip", [False, True])
def test_http_transport_contract(use_gzip: bool) -> None:
    api = FakeEdgeApi()
    tr = HttpTransport("http://api.test", gzip=use_gzip, client=httpx.Client(transport=httpx.MockTransport(api)))
    batch = [ev(i) for i in range(1, 6)]
    assert tr.send(batch) == [e.event_id for e in batch]
    assert tr.send(batch) == [e.event_id for e in batch]          # re-delivery: duplicates, still OK
    req = api.requests[0]
    assert req.method == "POST" and req.url.path == "/api/v1/edge/events"
    assert req.headers["content-type"] == "application/json"
    assert (req.headers.get("content-encoding") == "gzip") is use_gzip
    assert set(api.store) == {e.event_id for e in batch}
    assert tr.stats["accepted"] == 5 and tr.stats["duplicates"] == 5
    assert decode_events(encode_events(batch, gzip=True)) == batch


def test_http_transport_error_mapping() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    batch = [ev(1)]
    with pytest.raises(TransportUnavailable):
        HttpTransport("http://api.test", client=httpx.Client(transport=httpx.MockTransport(refuse))).send(batch)
    api = FakeEdgeApi()
    tr = HttpTransport("http://api.test", client=httpx.Client(transport=httpx.MockTransport(api)))
    for status, exc in ((503, TransportUnavailable), (429, TransportUnavailable), (422, TransportRejected)):
        api.status = status
        with pytest.raises(exc):
            tr.send(batch)
    bogus = HttpTransport("http://api.test", client=httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"accepted": 0, "duplicates": 0}))))
    with pytest.raises(TransportError):
        bogus.send(batch)                                         # counts do not add up -> not confirmed


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_http_round_trip_over_real_socket(tmp_path: Path) -> None:
    """EdgeNode -> HttpTransport -> real TCP -> stdlib HTTP stub; measures sync throughput."""
    store: dict[str, dict] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            items = json.loads(body)
            new = [i for i in items if i["event_id"] not in store]
            store.update({i["event_id"]: i for i in new})
            out = json.dumps({"accepted": len(new), "duplicates": len(items) - len(new)}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", _free_port()), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        tr = HttpTransport(f"http://127.0.0.1:{server.server_address[1]}", gzip=True,
                           client=httpx.Client(timeout=10.0, trust_env=False))
        with RingBuffer(tmp_path / "h.sqlite") as buf:
            node = EdgeNode("dev-h", buf, tr, batch_size=500)
            for i in range(2000):
                node.ingest("air_temperature", 10.0 + (i % 7), "degC", T0 + timedelta(minutes=15 * i))
            t0 = time.perf_counter()
            res = node.sync()
            dt = time.perf_counter() - t0
        tr.close()
    finally:
        server.shutdown()
        server.server_close()
    assert res["sent"] == 2000 and res["pending"] == 0 and res["batches"] == 4
    assert len(store) == 2000
    print(f"\n[edge] HTTP sync over localhost (gzip, 500/batch): {2000 / dt:.0f} events/s; "
          f"wire bytes/event={tr.stats['body_bytes'] / 2000:.1f}, raw JSON bytes/event="
          f"{tr.stats['raw_json_bytes'] / 2000:.1f}")


class FakePaho:
    """Minimal paho-compatible client: CONNACK on loop_start, optional PUBACK on publish."""

    def __init__(self, *, puback: bool = True, connect_ok: bool = True,
                 puback_reason: ReasonCode | None = None) -> None:
        self.puback, self.connect_ok, self.puback_reason = puback, connect_ok, puback_reason
        self.on_connect = self.on_publish = self.on_disconnect = None
        self.connected = False
        self.published: list[tuple[str, bytes, int]] = []
        self._mid = 0

    def connect(self, host: str, port: int, keepalive: int = 60) -> None:
        if not self.connect_ok:
            raise ConnectionRefusedError("refused")
        self.connected = True

    def loop_start(self) -> None:
        self.on_connect(self, None, {}, ReasonCode(PacketTypes.CONNACK, "Success"), None)

    def loop_stop(self) -> None:
        pass

    def disconnect(self) -> None:
        self.connected = False

    def is_connected(self) -> bool:
        return self.connected

    def publish(self, topic: str, payload: bytes, qos: int = 0) -> mqtt.MQTTMessageInfo:
        self._mid += 1
        info = mqtt.MQTTMessageInfo(self._mid)
        self.published.append((topic, payload, qos))
        if self.puback:
            self.on_publish(self, None, self._mid,
                            self.puback_reason or ReasonCode(PacketTypes.PUBACK, "Success"), None)
            info._set_as_published()
        return info


def test_mqtt_confirms_only_after_puback_fake_client() -> None:
    batch = [ev(1, device="dev-a"), ev(2, device="dev-a"), ev(1, device="dev-b")]
    fake = FakePaho()
    tr = MqttTransport("broker.test", 1883, client_factory=lambda: fake, publish_timeout=0.2)
    assert sorted(tr.send(batch)) == sorted(e.event_id for e in batch)
    assert [(t, q) for t, _, q in fake.published] == [("agroduet/dev-a/events", 1), ("agroduet/dev-b/events", 1)]
    assert decode_events(fake.published[0][1]) == batch[:2]
    # broker never acknowledges -> nothing confirmed, the node keeps the events
    silent = MqttTransport("broker.test", 1883, client_factory=lambda: FakePaho(puback=False),
                           publish_timeout=0.2)
    with pytest.raises(TransportUnavailable):
        silent.send(batch)
    # MQTT v5 PUBACK with a failure reason code (0x87 Not authorized) is not a confirmation
    denied = MqttTransport("broker.test", 1883, publish_timeout=0.2, client_factory=lambda: FakePaho(
        puback_reason=ReasonCode(PacketTypes.PUBACK, identifier=0x87)))
    with pytest.raises(TransportUnavailable):
        denied.send(batch)
    refused = MqttTransport("broker.test", 1883, client_factory=lambda: FakePaho(connect_ok=False))
    with pytest.raises(TransportUnavailable):
        refused.send(batch)
    with pytest.raises(ValueError):
        MqttTransport("broker.test", qos=0)


def test_mqtt_node_keeps_events_without_puback(tmp_path: Path) -> None:
    with RingBuffer(tmp_path / "m.sqlite") as buf:
        node = EdgeNode("dev-a", buf, MqttTransport(
            "broker.test", client_factory=lambda: FakePaho(puback=False), publish_timeout=0.1))
        node.ingest("air_temperature", 10.0, "degC", T0)
        res = node.sync()
        assert res["sent"] == 0 and res["pending"] == 1 and "PUBACK" in res["error"]


class _AmqttBroker:
    """amqtt broker running in a background thread with its own event loop."""

    def __init__(self, port: int) -> None:
        from amqtt.broker import Broker

        self.port = port
        self.loop = asyncio.new_event_loop()
        self.broker = None
        started = threading.Event()
        cfg = {"listeners": {"default": {"type": "tcp", "bind": f"127.0.0.1:{port}"}},
               "plugins": {"amqtt.plugins.authentication.AnonymousAuthPlugin": {"allow_anonymous": True}}}

        async def start() -> None:
            self.broker = Broker(cfg)       # created inside the loop that will run it
            await self.broker.start()

        def run() -> None:
            asyncio.set_event_loop(self.loop)
            self.loop.run_until_complete(start())
            started.set()
            self.loop.run_forever()

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        assert started.wait(15), "amqtt broker did not start"

    def stop(self) -> None:
        asyncio.run_coroutine_threadsafe(self.broker.shutdown(), self.loop).result(15)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(15)


def test_mqtt_against_inprocess_amqtt_broker_with_broker_outage(tmp_path: Path) -> None:
    pytest.importorskip("amqtt")
    port = _free_port()
    broker = _AmqttBroker(port)
    received: list[tuple[str, bytes]] = []
    sub = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2, client_id="test-sub")
    sub.on_message = lambda c, u, m: received.append((m.topic, m.payload))
    sub.connect("127.0.0.1", port)
    sub.loop_start()
    sub.subscribe("agroduet/+/events", qos=1)
    time.sleep(0.5)
    tr = MqttTransport("127.0.0.1", port, connect_timeout=3.0, publish_timeout=5.0)
    try:
        with RingBuffer(tmp_path / "mq.sqlite") as buf:
            node = EdgeNode("dev-mq", buf, tr, backoff_base_s=0.0, backoff_jitter=0.0)
            for i in range(30):
                node.ingest("air_temperature", 10.0 + i / 10, "degC", T0 + timedelta(minutes=15 * i))
            res = node.sync()
            assert res["sent"] == 30 and res["pending"] == 0, res
            deadline = time.time() + 5
            while not received and time.time() < deadline:
                time.sleep(0.05)
            assert received and received[0][0] == "agroduet/dev-mq/events"
            assert [e.seq for e in decode_events(received[0][1])] == list(range(1, 31))
            sub.disconnect()
            sub.loop_stop()
            broker.stop()                                     # uplink outage: broker gone
            time.sleep(0.5)
            node.ingest("air_temperature", 9.0, "degC", T0 + timedelta(hours=8))
            res = node.sync()
            assert res["sent"] == 0 and res["pending"] == 1 and res["error"], res
    finally:
        tr.close()
        if broker.thread.is_alive():
            broker.stop()


# ================================================================================ flaky / sim
def test_flaky_transport_outage_windows_and_reproducible_failures() -> None:
    clock = SimClock(T0)
    sink = MemoryTransport()
    flaky = FlakyTransport(sink, outages=[(T0 + timedelta(hours=1), T0 + timedelta(hours=2))], clock=clock)
    assert flaky.send([ev(1)])
    clock.now = T0 + timedelta(hours=1, minutes=30)
    with pytest.raises(TransportUnavailable):
        flaky.send([ev(2)])
    clock.now = T0 + timedelta(hours=2)
    assert flaky.send([ev(3)])
    outcomes = []
    for seed in (1, 1):
        f = FlakyTransport(MemoryTransport(), failure_rate=0.5, seed=seed)
        row = []
        for i in range(20):
            try:
                f.send([ev(i)])
                row.append(True)
            except TransportUnavailable:
                row.append(False)
        outcomes.append(row)
    assert outcomes[0] == outcomes[1] and 0 < sum(outcomes[0]) < 20


def test_lost_acknowledgements_cause_redelivery_but_no_stored_duplicates(tmp_path: Path) -> None:
    sink = MemoryTransport()
    flaky = FlakyTransport(sink, ack_loss_rate=0.5, seed=3)
    with RingBuffer(tmp_path / "f.sqlite") as buf:
        node = EdgeNode("dev-1", buf, flaky, batch_size=7, backoff_base_s=0.0, backoff_jitter=0.0)
        for i in range(100):
            node.ingest("air_temperature", 10.0, "degC", T0 + timedelta(minutes=15 * i))
        for _ in range(200):
            if not len(buf):
                break
            node.sync()
        assert len(buf) == 0
    assert len(sink.events) == 100 and sink.duplicates > 0
    assert sorted(e.seq for e in sink.events.values()) == list(range(1, 101))


@pytest.mark.parametrize("ack_loss,failures", [(0.0, 0.0), (0.15, 0.05)])
def test_72h_outage_with_restart_loses_and_duplicates_nothing(tmp_path: Path, ack_loss: float,
                                                              failures: float) -> None:
    cfg = SimulationConfig(hours=72, outages_h=[(24.0, 60.0)], restart_at_h=42.0, replay=None,
                           db_path=str(tmp_path / "edge.sqlite"), ack_loss_rate=ack_loss,
                           failure_rate=failures, seed=7)
    rep = run_simulation(cfg)
    integ = rep["integrity"]
    assert rep["data"]["records"] == 288 and rep["data"]["channels"] == 12
    assert integ["generated"] == 3456 == integ["received_unique"]
    assert integ["lost"] == 0 and integ["duplicated_after_dedup"] == 0
    assert integ["pending_after_drain"] == 0 and integ["dropped_by_capacity"] == 0
    assert integ["seq_contiguous"]
    assert rep["restart"]["seq_after_reopen"] == rep["restart"]["seq_before"]
    assert rep["restart"]["pending_after_reopen"] == rep["restart"]["pending_before"] > 0
    assert rep["outage"]["max_pending"] >= 36 * 4 * 12          # whole outage buffered
    assert (integ["redeliveries"] > 0) is (ack_loss > 0)
    sizes = rep["payload_bytes_per_device_day"]["dlg-edge-01"]
    assert sizes["full_days"] == 3 and sizes["events"] == 11 * 96
    assert sizes["batch_500_gzip"] < sizes["per_record_time_gzip"] < sizes["per_record_time_json"]
    print(f"\n[edge] 72 h outage sim (ack_loss={ack_loss}, failures={failures}): "
          f"ingest {rep['throughput']['ingest_events_per_s']} ev/s, sync "
          f"{rep['throughput']['sync_events_per_s']} ev/s, redeliveries {integ['redeliveries']}, "
          f"station bytes/day json={sizes['per_record_time_json']:.0f} "
          f"gzip(per-record-time)={sizes['per_record_time_gzip']:.0f} "
          f"gzip(500-batches)={sizes['batch_500_gzip']:.0f}")


def test_outage_longer_than_capacity_reports_drops_as_loss(tmp_path: Path) -> None:
    cfg = SimulationConfig(hours=72, outages_h=[(24.0, 60.0)], replay=None, capacity=1000,
                           db_path=str(tmp_path / "small.sqlite"))
    integ = run_simulation(cfg)["integrity"]
    # records 24.0 h .. 60.0 h (145) are ingested before the first successful post-outage sync
    assert integ["dropped_by_capacity"] == (36 * 4 + 1) * 12 - 1000
    assert integ["lost"] == integ["dropped_by_capacity"]          # counted, never silent
    assert integ["received_unique"] == 3456 - integ["lost"]


def test_cloud_recomputes_identical_alert_ids(tmp_path: Path) -> None:
    sink = MemoryTransport()
    cfg = SimulationConfig(hours=72, outages_h=[], replay=None, receiver=sink,
                           db_path=str(tmp_path / "a.sqlite"))
    rep = run_simulation(cfg)
    local = set(rep["alerts"]["ids"])
    assert rep["alerts"]["count"] == len(local) > 0
    cloud = evaluate_events(sink.events.values(), crop="winter_wheat")
    assert {a.alert_id for a in cloud} == local


def test_replay_of_hourly_contract_csv(tmp_path: Path) -> None:
    hours = pd.date_range("2024-05-19 00:00", "2024-05-23 23:00", freq="h", name="time")
    df = pd.DataFrame({"temp": [10.0 + (i % 24) / 2 for i in range(len(hours))],
                       "rh": [95.0 if (i % 24) < 6 else 60.0 for i in range(len(hours))],
                       "precip": [0.8 if i % 24 == 12 else 0.0 for i in range(len(hours))],
                       "dewpoint": 5.0, "wind": 2.0,
                       "leaf_wet": [1 if (i % 24) < 6 else 0 for i in range(len(hours))],
                       "sm_0_7": 0.3}, index=hours)
    path = tmp_path / "weather_hourly_test.csv"
    df.to_csv(path, date_format="%Y-%m-%dT%H:%M")
    hourly = load_hourly_csv(path, "Europe/Berlin")
    stream = SensorStream(config.SITES["dlg-bernburg"], T0, 24, replay=hourly, replay_name=path.name)
    assert stream.provenance["air_temperature"].startswith("replay:")
    assert stream.provenance["solar_radiation"] == "synthetic"
    data = stream.data
    # 2024-05-20 12:00 CEST == 10:00 UTC; temp(12 h local) = 10 + 12/2 = 16
    assert data.loc[pd.Timestamp("2024-05-20 10:00", tz="UTC"), "air_temperature"] == pytest.approx(16.0)
    # 0.8 mm in the hour ending 12:00 local (10:00 UTC) -> 0.2 mm in each of the 4 slots of (09:00, 10:00]
    slots = data.loc[pd.Timestamp("2024-05-20 09:15", tz="UTC"):pd.Timestamp("2024-05-20 10:00", tz="UTC"),
                     "precipitation"]
    assert list(slots) == [0.2, 0.2, 0.2, 0.2] and data["precipitation"].sum() == pytest.approx(0.8)
    assert data["soil_moisture_10cm"].iloc[0] == pytest.approx(0.3)


def test_replay_of_b1_fixture_uses_its_documented_utc_offset() -> None:
    path = config.FIXTURE_DIR / "weather_hourly_dlg_2024.csv"
    if not path.exists():
        pytest.skip("B1 fixture weather_hourly_dlg_2024.csv not present")
    from agroduet.edge.simulate import fixture_utc_offset

    offset = fixture_utc_offset(path)
    assert offset == 1.0                                      # "local standard time UTC+1 (no DST)"
    hourly = load_hourly_csv(path, "Europe/Berlin", offset)
    raw = pd.read_csv(path, parse_dates=["time"]).set_index("time")
    assert hourly.loc[pd.Timestamp("2024-05-20 10:00", tz="UTC"), "temp"] == \
        raw.loc[pd.Timestamp("2024-05-20 11:00"), "temp"]
    rep = run_simulation(SimulationConfig(hours=24, outages_h=[], replay="auto"))
    assert rep["data"]["provenance"]["air_temperature"] == "replay:weather_hourly_dlg_2024.csv:temp"
    assert rep["integrity"]["lost"] == 0 and rep["integrity"]["generated"] == 24 * 4 * 12


def test_package_exports_are_lazy_and_cli_runs_as_module() -> None:
    import agroduet.edge as edge

    assert edge.EdgeNode is EdgeNode and edge.RingBuffer is RingBuffer
    with pytest.raises(AttributeError):
        _ = edge.NoSuchThing
    proc = subprocess.run([sys.executable, "-W", "error::RuntimeWarning", "-m", "agroduet.edge.node", "--help"],
                          cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0 and "--simulate" in proc.stdout, proc.stderr


def test_payload_sizes_counts_only_full_days() -> None:
    events = [ev(i + 1, ts=T0 + timedelta(minutes=15 * i)) for i in range(96 + 10)]
    sizes = payload_sizes(events)["dev-1"]
    assert sizes["full_days"] == 1 and sizes["events"] == 96
    assert sizes["daily_batch_gzip"] < sizes["daily_batch_json"]


def test_cli_simulation_and_status(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "report.json"
    db = tmp_path / "cli.sqlite"
    code = node_main(["--simulate", "--hours", "6", "--outage", "1-3", "--replay", "none",
                      "--restart-at", "2", "--db", str(db), "--out", str(out)])
    assert code == 0
    rep = json.loads(out.read_text(encoding="utf-8"))
    assert rep["integrity"]["generated"] == 6 * 4 * 12 and rep["integrity"]["lost"] == 0
    capsys.readouterr()
    assert node_main(["--status", "--db", str(db)]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["pending"] == 0 and status["appended_total"] == 288


# ------------------------------------------------------------------ credentials (review 2026-11-30)
def test_credentials_are_never_sent_in_cleartext_to_remote_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    """The API bearer token and MQTT credentials are refused over unencrypted links to non-loopback
    hosts (they used to be sent in cleartext); loopback lab set-ups and an explicit override work."""
    from agroduet.edge import transport as tp

    monkeypatch.delenv("AGRODUET_ALLOW_INSECURE_CREDENTIALS", raising=False)
    monkeypatch.delenv("AGRODUET_MQTT_TLS", raising=False)
    assert tp.is_loopback_host("127.0.0.1") and tp.is_loopback_host("[::1]") and tp.is_loopback_host("localhost")
    assert not tp.is_loopback_host("api.example.org") and not tp.is_loopback_host("192.168.1.10")
    with pytest.raises(ValueError, match="unencrypted"):
        tp.HttpTransport("http://api.example.org", token="t-not-a-secret")
    tp.HttpTransport("https://api.example.org", token="t-not-a-secret")             # TLS: fine
    tp.HttpTransport("http://127.0.0.1:8000", token="t-not-a-secret")               # loopback lab: fine
    tp.HttpTransport("http://api.example.org", token="t-not-a-secret", allow_insecure=True)
    with pytest.raises(ValueError, match="MQTT credentials"):
        tp.MqttTransport("broker.example.org", 1883, username="u", password="p-not-a-secret")
    assert tp.MqttTransport("broker.example.org", 8883, username="u", password="p", tls=True)._tls is True
    assert tp.MqttTransport("localhost", 1883, username="u", password="p")._tls is False
    monkeypatch.setenv("AGRODUET_MQTT_TLS", "1")
    assert tp.MqttTransport("broker.example.org", username="u", password="p")._tls is True
    monkeypatch.setenv("AGRODUET_MQTT_TLS", "0")
    monkeypatch.setenv("AGRODUET_ALLOW_INSECURE_CREDENTIALS", "1")
    assert tp.MqttTransport("broker.example.org", 1883, username="u", password="p")._tls is False


def test_cli_mqtt_tls_option_reaches_the_transport() -> None:
    from agroduet.edge import node as edge_node
    from agroduet.edge.simulate import SimulationConfig, _make_receiver

    args = edge_node.build_parser().parse_args(["--simulate", "--mqtt", "broker.example.org", "--mqtt-tls",
                                                "--mqtt-ca", "ca.pem"])
    cfg = SimulationConfig.from_cli(args)
    assert cfg.mqtt_tls is True and cfg.mqtt_ca == "ca.pem"
    tr = _make_receiver(cfg)
    assert tr._tls is True and tr._ca_certs == "ca.pem" and tr.port == 8883
