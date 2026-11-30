# SPDX-License-Identifier: Apache-2.0
"""T2 - edge-tier resilience: 72 h uplink outage, power loss, re-delivery, backlog drain, capacity.

Set-up: the real AgroDuet API (uvicorn, temporary SQLite store, ``AGRODUET_OFFLINE=1``) on localhost
and, per run, one edge-gateway process (:mod:`t2_edge_child`) with the real ``EdgeNode`` /
``RingBuffer`` / ``HttpTransport`` (gzip bodies), a scheduled outage and 15 % lost acknowledgements
(``FlakyTransport``). Stream: 12 channels (11-variable station + lower-canopy leaf-wetness device) every
15 min from 2024-05-20 00:00 UTC; temperature, humidity, rain, wind, leaf wetness and topsoil moisture
are replayed from the ERA5 fixture ``tests/fixtures/weather_hourly_dlg_2024.csv``, the other channels
are synthetic (seeded) - see :mod:`agroduet.edge.simulate`.

Protocols (5 seeds each):

* **P1 power loss mid-outage** - uplink down for the whole 72 h (3,456 readings); the gateway process is
  killed with ``TerminateProcess`` at a seeded moment between 30 and 42 h of data, restarted on the same
  buffer file, continues to 72 h, then drains the backlog when the uplink returns.
* **P2 power loss during the upload** - 72 h outage without kill; while draining, the process dies
  (``os._exit``) right after the server confirmed batch k (k = 1..3) and before the edge acknowledged
  it; the restarted process re-sends it.
* **D7 7-day outage** - 8,064 readings buffered with the default capacity (100,000) -> headroom; and the
  same with capacity 4,000 to show the documented oldest-drop behaviour and its loss accounting.

Ground truth is the API's SQLite store (read-only): every (device, seq) must be stored exactly once and
equal (variable, value, unit, qc, timestamp) to the deterministic stream; local edge alerts are compared
with an uninterrupted in-process reference run and with the alerts the cloud recomputed.

Output: ``validation/results/tech_t2_edge_resilience.json``. Usage::

    .venv/Scripts/python.exe validation/tech/t2_edge_resilience.py [--seeds 1 2 3 4 5]
"""
from __future__ import annotations

import argparse
import json
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (PY, RESULTS_DIR, ROOT, TECH_DIR, ApiServer, machine_info, now_iso, percentiles,  # noqa: E402
                    pkg_versions, rel, rounded, write_json)
from t2_edge_child import build_stream  # noqa: E402

from agroduet import config  # noqa: E402
from agroduet.edge.buffer import RingBuffer  # noqa: E402
from agroduet.edge.node import EdgeNode  # noqa: E402
from agroduet.edge.rules import normalize_reading  # noqa: E402
from agroduet.edge.simulate import SimClock, payload_sizes  # noqa: E402
from agroduet.models import EdgeEvent  # noqa: E402

OUT = RESULTS_DIR / "tech_t2_edge_resilience.json"
START = "2024-05-20T00:00:00+00:00"
ACK_LOSS = 0.15
CROP = "winter_wheat"


# ------------------------------------------------------------------------------------------------ helpers
def spawn(argv: list[str], logdir: Path, name: str, kill_at_h: float | None = None,
          kill_delay_ms: float = 0.0) -> dict[str, Any]:
    """Run one gateway lifetime; optionally kill it (TerminateProcess) shortly after ``kill_at_h`` of data.

    With ``kill_at_h`` the child pauses after that record (``K`` line); the parent answers ``go`` and calls
    ``Popen.kill()`` ``kill_delay_ms`` later, while the child is writing the following readings at full speed.
    """
    cmd = [PY, str(TECH_DIR / "t2_edge_child.py"), *argv]
    if kill_at_h is not None:
        cmd += ["--pause-at-h", f"{kill_at_h}"]
    err = open(logdir / f"{name}.stderr.txt", "wb")  # noqa: SIM115
    t0 = time.perf_counter()
    proc = subprocess.Popen(cmd, cwd=str(ROOT), stdout=subprocess.PIPE, stderr=err, text=True, bufsize=1,
                            stdin=subprocess.PIPE if kill_at_h is not None else subprocess.DEVNULL)
    lines: dict[str, list[dict[str, Any]]] = {"O": [], "P": [], "K": [], "S": [], "D": []}
    kill: dict[str, Any] | None = None
    assert proc.stdout is not None
    for line in proc.stdout:
        tag, _, payload = line.strip().partition(" ")
        if tag not in lines:
            continue
        obj = json.loads(payload)
        lines[tag].append(obj)
        if tag == "K" and kill is None and proc.stdin is not None:
            proc.stdin.write("go\n")
            proc.stdin.flush()
            t_go = time.perf_counter()
            while (time.perf_counter() - t_go) * 1000.0 < kill_delay_ms:
                pass                          # busy-wait: sub-millisecond resolution (time.sleep is ~1 ms on Windows)
            proc.kill()                       # Windows: TerminateProcess (abrupt, no clean-up)
            kill = {"paused_at": obj, "requested_delay_ms": kill_delay_ms,
                    "actual_go_to_kill_ms": round((time.perf_counter() - t_go) * 1000, 2),
                    "wall_s_since_spawn": round(time.perf_counter() - t0, 3)}
    rc = proc.wait()
    err.close()
    return {"name": name, "returncode": rc, "wall_s": round(time.perf_counter() - t0, 3), "kill": kill,
            "last_progress_reported": lines["P"][-1] if lines["P"] else None,
            "open_check": lines["O"][0] if lines["O"] else None, "confirmed_batches": lines["S"],
            "done": lines["D"][0] if lines["D"] else None}


def expected_events(seed: int, hours: float, device: str) -> list[tuple[tuple[str, int], dict[str, Any]]]:
    """(device, seq) -> canonical reading, in stream (= buffer insertion) order."""
    stream = build_stream(seed, datetime.fromisoformat(START), hours, device, "auto")
    ordinal: Counter[str] = Counter()
    out = []
    for ts, readings in stream:
        for r in readings:
            ordinal[r.device_id] += 1
            value, unit, qc = normalize_reading(r.variable, r.value, r.unit)
            out.append(((r.device_id, ordinal[r.device_id]),
                        {"variable": r.variable, "value": value, "unit": unit, "qc": qc,
                         "ts": ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")}))
    return out


def reference_alerts(seed: int, hours: float, device: str, tmp: Path) -> list[str]:
    """Alert ids of an UNINTERRUPTED run of the same stream (in-process, no uplink)."""
    db = tmp / f"ref_{device}.sqlite"
    buf = RingBuffer(db)
    clock = SimClock(datetime.fromisoformat(START))
    site = config.SITES["dlg-bernburg"]
    devs = [device, f"{device}-lwc"]
    nodes = {d: EdgeNode(d, buf, None, site.lat, site.lon, crop=CROP, clock=clock, seed=seed) for d in devs}
    ids: list[str] = []
    for ts, readings in build_stream(seed, datetime.fromisoformat(START), hours, device, "auto"):
        clock.now = ts
        for r in readings:
            ids += [a.alert_id for a in nodes[r.device_id].ingest(r.variable, r.value, r.unit, ts)]
    for n in nodes.values():
        ids += [a.alert_id for a in n.flush_rules()]
    buf.close()
    return ids


def edge_db_alerts(db: Path) -> list[str]:
    con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try:
        return [r[0] for r in con.execute("SELECT alert_id FROM alerts ORDER BY pos")]
    finally:
        con.close()


def server_audit(api_db: Path, device: str, expected: list[tuple[tuple[str, int], dict[str, Any]]],
                 expected_keys: set[tuple[str, int]] | None = None) -> dict[str, Any]:
    """Compare the API store with the deterministic stream."""
    devs = (device, f"{device}-lwc")
    con = sqlite3.connect(f"file:{api_db.as_posix()}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT device_id, seq, variable, value, unit, qc, ts, event_id FROM edge_events "
                           "WHERE device_id IN (?, ?)", devs).fetchall()
        alerts = con.execute("SELECT alert_id, triggered_locally FROM edge_alerts WHERE device_id IN (?, ?)",
                             devs).fetchall()
    finally:
        con.close()
    exp = dict(expected)
    want = expected_keys if expected_keys is not None else set(exp)
    keys = Counter((r[0], r[1]) for r in rows)
    stored = set(keys)
    mismatched = []
    for dev, seq, var, value, unit, qc, ts, _eid in rows:
        e = exp.get((dev, seq))
        if e is None:
            continue
        if (var, unit, qc, ts) != (e["variable"], e["unit"], e["qc"], e["ts"]) or abs(value - e["value"]) > 1e-9:
            mismatched.append([dev, seq])
    per_dev = {}
    for d in devs:
        seqs = sorted(s for (dd, s) in stored if dd == d)
        per_dev[d] = {"rows": sum(c for (dd, _), c in keys.items() if dd == d), "distinct_seq": len(seqs),
                      "min_seq": seqs[0] if seqs else None, "max_seq": seqs[-1] if seqs else None,
                      "contiguous": bool(seqs) and seqs == list(range(seqs[0], seqs[-1] + 1))}
    return {"rows": len(rows), "expected": len(want), "per_device": per_dev,
            "stored_duplicates_same_device_seq": sum(c - 1 for c in keys.values() if c > 1),
            "distinct_event_ids": len({r[7] for r in rows}),
            "missing": len(want - stored), "unexpected": len(stored - want),
            "value_mismatches": len(mismatched), "value_mismatch_examples": mismatched[:5],
            "cloud_alert_ids": sorted(a[0] for a in alerts)}


def events_from_server(api_db: Path, device: str) -> list[EdgeEvent]:
    con = sqlite3.connect(f"file:{api_db.as_posix()}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT event_id, device_id, seq, ts, variable, value, unit, lat, lon, qc FROM edge_events "
                           "WHERE device_id IN (?, ?) ORDER BY device_id, seq", (device, f"{device}-lwc")).fetchall()
    finally:
        con.close()
    return [EdgeEvent(event_id=r[0], device_id=r[1], seq=r[2],
                      ts=datetime.strptime(r[3], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc),
                      variable=r[4], value=r[5], unit=r[6], lat=r[7], lon=r[8], qc=r[9]) for r in rows]


def child_args(server: ApiServer, db: Path, device: str, seed: int, hours: float, report: Path,
               capacity: int = 100_000, extra: list[str] | None = None, ack_loss: float = ACK_LOSS) -> list[str]:
    return ["--db", str(db), "--api", server.base, "--device-id", device, "--seed", str(seed),
            "--start", START, "--hours", f"{hours:g}", "--outage", f"0-{hours:g}", "--ack-loss", str(ack_loss),
            "--gzip", "--capacity", str(capacity), "--crop", CROP, "--report", str(report), *(extra or [])]


def load_report(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def drain_metrics(rep: dict[str, Any]) -> dict[str, Any]:
    d = rep["drain"]
    drained = d["pending_before"]
    wall = d.get("wall_upload_s") or 0.0
    return {"events_drained": drained, "wall_upload_s": wall,
            "events_per_s_wall": round(drained / wall, 1) if wall else None,
            "sim_first_attempt_after_outage_end_s": d.get("sim_first_attempt_after_outage_end_s"),
            "sim_reconnect_delay_s": d.get("sim_reconnect_delay_s"),
            "sim_outage_end_to_empty_s": d.get("sim_outage_end_to_empty_s"),
            "attempts_after_outage_end": d.get("attempts_after_outage_end"),
            "failed_attempts_after_outage_end": d.get("failed_attempts_after_outage_end")}


def batches_summary(*phases: dict[str, Any]) -> dict[str, Any]:
    allb = [b for ph in phases for b in ph["confirmed_batches"]]
    return {"server_confirmed_batches": len(allb),
            "server_reported_duplicates": sum(b["duplicates"] or 0 for b in allb),
            "server_reported_accepted": sum(b["accepted"] or 0 for b in allb),
            "wire_body_bytes_gzip": sum(b["body_bytes"] for b in allb),
            "raw_json_bytes": sum(b["raw_json_bytes"] for b in allb),
            "batch_post_ms": percentiles([b["ms"] for b in allb], (50, 95))}


def ingest_rate(*reports: dict[str, Any] | None) -> dict[str, Any]:
    ms = [x for r in reports if r for x in r["ingest"]["ingest_call_ms"]]
    n = sum(r["ingest"]["readings_ingested"] for r in reports if r)
    wall = sum(r["ingest"]["wall_s"] for r in reports if r)
    return {"readings": n, "ingest_call_ms": percentiles(ms, (50, 95, 99)),
            "loop_events_per_s": round(n / wall, 1) if wall else None,
            "note": "loop rate includes EdgeNode.sync() after every record (fails fast during the outage)"}


# ------------------------------------------------------------------------------------------------ protocols
def run_p1(server: ApiServer, seed: int, tmp: Path, ack_loss: float = ACK_LOSS, prefix: str = "t2p1") -> dict[str, Any]:
    dev = f"{prefix}-s{seed}"
    db = tmp / f"{dev}.sqlite"
    rng = random.Random(1000 + seed)
    kill_h = round(30.0 + 12.0 * rng.random(), 2)
    delay = round(rng.uniform(0.2, 6.0), 2)
    a = spawn(child_args(server, db, dev, seed, 72, tmp / f"{dev}_A.json", ack_loss=ack_loss), tmp, f"{dev}_A",
              kill_h, delay)
    b = spawn(child_args(server, db, dev, seed, 72, tmp / f"{dev}_B.json", ack_loss=ack_loss), tmp, f"{dev}_B")
    rep_b = load_report(tmp / f"{dev}_B.json")
    exp = expected_events(seed, 72, dev)
    audit = server_audit(server.db_path, dev, exp)
    ref = reference_alerts(seed, 72, dev, tmp)
    edge_alerts = edge_db_alerts(db)
    oc = b["open_check"]
    reported = (a["last_progress_reported"] or {}).get("seq", {})
    durable = all(oc["last_seq"].get(d, 0) >= s for d, s in reported.items())
    sizes = payload_sizes(events_from_server(server.db_path, dev), 500)
    st_seq, lwc_seq = oc["last_seq"][dev], oc["last_seq"][f"{dev}-lwc"]
    paused = (a["kill"] or {}).get("paused_at", {}).get("seq", {})
    return {
        "seed": seed, "device": dev, "ack_loss_rate": ack_loss, "kill_target_h": kill_h,
        "phase_A": {"returncode": a["returncode"], "killed": a["kill"] is not None, "kill": a["kill"],
                    "last_progress_reported": a["last_progress_reported"],
                    "readings_written_after_resume_before_kill": (st_seq + lwc_seq) - sum(paused.values()) if paused else None,
                    "kill_landed_inside_a_record": not (st_seq % 11 == 0 and st_seq // 11 == lwc_seq),
                    "hours_of_data_durable_at_kill": round(lwc_seq / 4.0, 2)},
        "restart_open_check": oc,
        "durability_all_reported_readings_present_after_kill": durable,
        "phase_B": {"returncode": b["returncode"], "first_new_record": rep_b["ingest"]["first_new_record"] if rep_b else None,
                    "readings_ingested": rep_b["ingest"]["readings_ingested"] if rep_b else None,
                    "readings_skipped_already_stored": rep_b["ingest"]["readings_skipped_already_stored"] if rep_b else None,
                    "seq_mismatch": rep_b["ingest"]["seq_mismatch"] if rep_b else None,
                    "peak_pending": rep_b["ingest"]["peak_pending"] if rep_b else None,
                    "final": rep_b["final"] if rep_b else None, "flaky_counts": rep_b["transport"]["flaky"] if rep_b else None},
        "drain": drain_metrics(rep_b) if rep_b else None,
        "batches": batches_summary(a, b),
        "ingest": ingest_rate(load_report(tmp / f"{dev}_A.json"), rep_b),
        "server_audit": {k: v for k, v in audit.items() if k != "cloud_alert_ids"},
        "lost": audit["missing"],
        "alerts": {"reference_uninterrupted": len(ref), "edge_after_kill_and_resume": len(edge_alerts),
                   "edge_equals_reference": sorted(ref) == sorted(edge_alerts),
                   "cloud_recomputed": len(audit["cloud_alert_ids"]),
                   "cloud_equals_reference": sorted(ref) == audit["cloud_alert_ids"],
                   "only_in_reference": sorted(set(ref) - set(audit["cloud_alert_ids"])),
                   "only_in_cloud": sorted(set(audit["cloud_alert_ids"]) - set(ref))},
        "payload_bytes_per_device_day": sizes,
    }


def run_p2(server: ApiServer, seed: int, tmp: Path) -> dict[str, Any]:
    dev = f"t2p2-s{seed}"
    db = tmp / f"{dev}.sqlite"
    k = 1 + seed % 3
    a = spawn(child_args(server, db, dev, seed, 72, tmp / f"{dev}_A.json", extra=["--crash-after-batches", str(k)]),
              tmp, f"{dev}_A")
    b = spawn(child_args(server, db, dev, seed, 72, tmp / f"{dev}_B.json"), tmp, f"{dev}_B")
    rep_b = load_report(tmp / f"{dev}_B.json")
    exp = expected_events(seed, 72, dev)
    audit = server_audit(server.db_path, dev, exp)
    first_b = b["confirmed_batches"][0] if b["confirmed_batches"] else None
    return {
        "seed": seed, "device": dev, "crash_after_server_confirmed_batch": k,
        "phase_A": {"returncode": a["returncode"], "batches_confirmed_before_crash": len(a["confirmed_batches"]),
                    "events_in_crash_batch": a["confirmed_batches"][-1]["events"] if a["confirmed_batches"] else None},
        "restart_open_check": b["open_check"],
        "phase_B": {"returncode": b["returncode"], "readings_ingested": rep_b["ingest"]["readings_ingested"] if rep_b else None,
                    "first_batch_after_restart": first_b, "final": rep_b["final"] if rep_b else None},
        "drain_after_restart": drain_metrics(rep_b) if rep_b else None,
        "batches": batches_summary(a, b),
        "server_audit": {k2: v for k2, v in audit.items() if k2 != "cloud_alert_ids"},
        "lost": audit["missing"],
    }


def run_d7(server: ApiServer, seed: int, capacity: int, dev: str, tmp: Path) -> dict[str, Any]:
    db = tmp / f"{dev}.sqlite"
    hours = 168.0
    a = spawn(child_args(server, db, dev, seed, hours, tmp / f"{dev}.json", capacity=capacity), tmp, dev)
    rep = load_report(tmp / f"{dev}.json")
    exp = expected_events(seed, hours, dev)
    total = len(exp)
    keep = {key for key, _ in exp[max(0, total - capacity):]}      # FIFO: the newest `capacity` survive
    audit = server_audit(server.db_path, dev, exp, expected_keys=keep)
    peak = rep["ingest"]["peak_pending"] if rep else {}
    files = peak.get("db_files_at_end_of_ingest", {})
    pend = peak.get("pending") or 0
    per_event = files.get("total", 0) / pend if pend else None
    main_per_event = files.get("db", 0) / pend if pend else None
    per_day = 12 * 96
    return {
        "device": dev, "seed": seed, "hours": hours, "capacity": capacity, "readings_generated": total,
        "returncode": a["returncode"], "peak_pending": pend,
        "buffer_files_at_peak_bytes": files,
        "sqlite_pragmas": (rep or {}).get("open_check", {}).get("sqlite_pragmas"),
        "bytes_per_buffered_event_all_files": round(per_event, 1) if per_event else None,
        "bytes_per_buffered_event_main_db_file": round(main_per_event, 1) if main_per_event else None,
        "capacity_utilisation_at_peak": round(pend / capacity, 4) if capacity else None,
        "capacity_headroom_factor": round(capacity / pend, 1) if pend else None,
        "days_of_12ch_15min_data_capacity_holds": round(capacity / per_day, 1),
        "extrapolated_buffer_bytes_at_capacity": (round(main_per_event * capacity + files.get("db_wal", 0)
                                                        + files.get("db_shm", 0)) if main_per_event else None),
        "extrapolation_method": "main DB bytes per pending event (measured at the peak) x capacity + the WAL and "
                                "SHM sizes measured at the peak (the WAL is bounded by SQLite's auto-checkpoint, "
                                "see sqlite_pragmas); a linear extrapolation, not a measurement at 100,000 events",
        "dropped_by_capacity": rep["final"]["stats"]["dropped"] if rep else None,
        "invariant_ok": rep["final"]["invariant_ok"] if rep else None,
        "integrity_check": rep["final"]["integrity_check"] if rep else None,
        "drain": drain_metrics(rep) if rep else None,
        "batches": batches_summary(a),
        "ingest": ingest_rate(rep),
        "server_audit": {k: v for k, v in audit.items() if k != "cloud_alert_ids"},
        "unaccounted_loss": total - audit["rows"] - (rep["final"]["stats"]["dropped"] if rep else 0),
    }


def summarise_p1(p1: list[dict[str, Any]]) -> dict[str, Any]:
    def stat(values: list[float]) -> dict[str, Any]:
        return percentiles(values, (50,))
    dev_days = 2 * 3
    return {
            "runs": len(p1), "ack_loss_rate": p1[0]["ack_loss_rate"] if p1 else None,
            "readings_per_run": [r["server_audit"]["expected"] for r in p1],
            "kill_landed_inside_a_record_per_run": [r["phase_A"]["kill_landed_inside_a_record"] for r in p1],
            "hours_of_data_durable_at_kill_per_run": [r["phase_A"]["hours_of_data_durable_at_kill"] for r in p1],
            "readings_written_between_go_and_kill_per_run": [r["phase_A"]["readings_written_after_resume_before_kill"] for r in p1],
            "lost_per_run": [r["lost"] for r in p1],
            "stored_duplicates_per_run": [r["server_audit"]["stored_duplicates_same_device_seq"] for r in p1],
            "value_mismatches_per_run": [r["server_audit"]["value_mismatches"] for r in p1],
            "redeliveries_server_reported_per_run": [r["batches"]["server_reported_duplicates"] for r in p1],
            "kill_point_h_per_run": [r["phase_A"]["last_progress_reported"]["h"] if r["phase_A"]["last_progress_reported"] else None for r in p1],
            "durable_after_kill_all_runs": all(r["durability_all_reported_readings_present_after_kill"] for r in p1),
            "integrity_check_after_kill": sorted({";".join(r["restart_open_check"]["integrity_check"]) for r in p1}),
            "invariant_after_kill_all_runs": all(r["restart_open_check"]["invariant_ok"] for r in p1),
            "edge_alerts_equal_uninterrupted_reference_all_runs": all(r["alerts"]["edge_equals_reference"] for r in p1),
            "cloud_alerts_equal_reference_all_runs": all(r["alerts"]["cloud_equals_reference"] for r in p1),
            "sim_first_attempt_after_outage_end_s": stat([r["drain"]["sim_first_attempt_after_outage_end_s"] for r in p1]),
            "failed_attempts_after_outage_end_per_run": [r["drain"]["failed_attempts_after_outage_end"] for r in p1],
            "sim_reconnect_delay_s": stat([r["drain"]["sim_reconnect_delay_s"] for r in p1]),
            "sim_outage_end_to_buffer_empty_s": stat([r["drain"]["sim_outage_end_to_empty_s"] for r in p1]),
            "wall_upload_s_3456_events": stat([r["drain"]["wall_upload_s"] for r in p1]),
            "drain_events_per_s_wall": stat([r["drain"]["events_per_s_wall"] for r in p1]),
            "ingest_call_ms_p50_per_run": [r["ingest"]["ingest_call_ms"]["p50"] for r in p1],
            "ingest_call_ms_p95_per_run": [r["ingest"]["ingest_call_ms"]["p95"] for r in p1],
            "wire_gzip_bytes_per_device_day_incl_redeliveries": stat(
                [r["batches"]["wire_body_bytes_gzip"] / dev_days for r in p1]),
            "payload_sizes_daily_batch_gzip_station": stat(
                [r["payload_bytes_per_device_day"][r["device"]]["daily_batch_gzip"] for r in p1]),
            "payload_sizes_batch_500_gzip_station": stat(
                [r["payload_bytes_per_device_day"][r["device"]]["batch_500_gzip"] for r in p1]),
            "payload_sizes_per_record_time_gzip_station": stat(
                [r["payload_bytes_per_device_day"][r["device"]]["per_record_time_gzip"] for r in p1]),
            "payload_sizes_daily_batch_json_station": stat(
                [r["payload_bytes_per_device_day"][r["device"]]["daily_batch_json"] for r in p1]),
            "payload_sizes_batch_500_gzip_lwc": stat(
                [r["payload_bytes_per_device_day"][f"{r['device']}-lwc"]["batch_500_gzip"] for r in p1]),
    }


def summarise_p2(p2: list[dict[str, Any]]) -> dict[str, Any]:
    return {
            "runs": len(p2), "lost_per_run": [r["lost"] for r in p2],
            "stored_duplicates_per_run": [r["server_audit"]["stored_duplicates_same_device_seq"] for r in p2],
            "value_mismatches_per_run": [r["server_audit"]["value_mismatches"] for r in p2],
            "redeliveries_server_reported_per_run": [r["batches"]["server_reported_duplicates"] for r in p2],
            "crash_exit_codes": [r["phase_A"]["returncode"] for r in p2],
            "first_batch_after_restart_duplicates": [((r["phase_B"]["first_batch_after_restart"] or {}).get("duplicates"))
                                                     for r in p2],
            "integrity_check_after_crash": sorted({";".join(r["restart_open_check"]["integrity_check"]) for r in p2}),
            "invariant_after_crash_all_runs": all(r["restart_open_check"]["invariant_ok"] for r in p2),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--seeds", type=int, nargs="+", default=[1, 2, 3, 4, 5])
    ap.add_argument("--keep-tmp", action="store_true")
    args = ap.parse_args(argv)
    tmp = Path(tempfile.mkdtemp(prefix="agroduet-t2-"))
    devices = ([f"t2p1-s{s}" for s in args.seeds] + [f"t2p1c-s{s}" for s in args.seeds]
               + [f"t2p2-s{s}" for s in args.seeds] + ["t2d7-s1", "t2cap-s1"])
    crops = ",".join(f"{d}={CROP},{d}-lwc={CROP}" for d in devices)
    server = ApiServer(env={"AGRODUET_OFFLINE": "1", "AGRODUET_EDGE_DEVICE_CROPS": crops}, db_path=tmp / "api_t2.db")
    result: dict[str, Any] = {"task": "T2 edge resilience", "generated_at": now_iso(), "machine": machine_info(),
                              "versions": pkg_versions(["httpx", "fastapi", "uvicorn", "pydantic"]),
                              "sqlite": sqlite3.sqlite_version,
                              "setup": {"api": "agroduet.api.main:app via uvicorn (1 worker), localhost, AGRODUET_OFFLINE=1",
                                        "stream": "12 channels @ 15 min from 2024-05-20T00:00Z; ERA5 replay "
                                                  "(weather_hourly_dlg_2024.csv) + seeded synthetic channels",
                                        "uplink": f"HttpTransport gzip -> API; FlakyTransport outage over the whole run; "
                                                  f"ack_loss_rate {ACK_LOSS} (P1, P2, D7) or 0 (P1 clean); batch 500; "
                                                  "EdgeNode back-off 2 s doubling, cap 300 s, +-10 % jitter",
                                        "kill": "P1: the gateway process pauses after a seeded record between 30 and 42 h of "
                                                "data, is told to continue and is killed with TerminateProcess 0.2-6 ms later (busy-wait) "
                                                "while writing the next readings; P2: os._exit right after the k-th "
                                                "server-confirmed batch of the backlog upload, before the edge ack",
                                        "clock": "simulated (SimClock): outage, back-off and reconnect delays are simulated time; "
                                                 "upload times are wall-clock times of the real HTTP calls on localhost",
                                        "buffer_durability_note": "RingBuffer uses SQLite WAL with synchronous=NORMAL: committed "
                                                 "data survive an application crash/kill; an OS crash or real power cut may roll "
                                                 "back the most recent transactions (SQLite docs) - a kernel-level power cut was "
                                                 "NOT simulated here"},
                              "seeds": args.seeds}
    try:
        result["api_start_s"] = round(server.start(), 3)
        result["P1"] = [run_p1(server, s, tmp) for s in args.seeds]
        result["P1_clean"] = [run_p1(server, s, tmp, ack_loss=0.0, prefix="t2p1c") for s in args.seeds]
        result["P2"] = [run_p2(server, s, tmp) for s in args.seeds]
        result["D7"] = run_d7(server, 1, 100_000, "t2d7-s1", tmp)
        result["D7_capacity_4000"] = run_d7(server, 1, 4_000, "t2cap-s1", tmp)
        result["summary"] = {"P1_power_loss_mid_outage_ack_loss_15pct": summarise_p1(result["P1"]),
                             "P1_power_loss_mid_outage_no_ack_loss": summarise_p1(result["P1_clean"]),
                             "P2_power_loss_during_upload": summarise_p2(result["P2"])}
        result["api_log_tail"] = server.log_tail(15)
    finally:
        server.stop()
        if args.keep_tmp:
            result["tmp_dir"] = str(tmp)
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    write_json(OUT, rounded(result, 4))
    s = result["summary"]
    print(json.dumps(rounded(s, 3), indent=1))
    print("D7:", {k: result["D7"][k] for k in ("peak_pending", "bytes_per_buffered_event_main_db_file", "extrapolated_buffer_bytes_at_capacity", "dropped_by_capacity",
                                                 "unaccounted_loss")}, result["D7"]["drain"])
    print("D7 cap 4000:", {k: result["D7_capacity_4000"][k] for k in ("peak_pending", "dropped_by_capacity",
                                                                       "unaccounted_loss")},
          {k: result["D7_capacity_4000"]["server_audit"][k] for k in ("rows", "expected", "missing", "unexpected")})
    print("written", rel(OUT))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
