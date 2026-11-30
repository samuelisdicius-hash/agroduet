# SPDX-License-Identifier: Apache-2.0
"""Child process of T2: ONE lifetime of an edge-gateway process (start or resume -> ingest -> drain).

The parent (:mod:`t2_edge_resilience`) starts this script, may kill it abruptly at any moment
(``TerminateProcess`` on Windows = no clean-up, no ``finally`` blocks, open SQLite transaction
abandoned) and then starts it again on the same ring-buffer file, exactly like a gateway that loses
power and reboots. Everything below uses the real library classes: :class:`agroduet.edge.node.EdgeNode`,
:class:`agroduet.edge.buffer.RingBuffer` (SQLite WAL), :class:`agroduet.edge.transport.HttpTransport`
to the real API, :class:`~agroduet.edge.transport.FlakyTransport` for the scheduled uplink outage and
lost acknowledgements, and the deterministic sensor stream of :mod:`agroduet.edge.simulate`.

On (re)start the script
  1. opens the buffer (SQLite recovers the WAL), runs ``PRAGMA integrity_check`` and records the
     persisted counters (``appended_total == acked_total + pending + dropped`` must hold);
  2. regenerates the same deterministic 12-channel stream and skips every reading whose per-device
     ordinal is <= the device's persisted ``last_seq`` (those readings are already stored), so a
     reading that was being written when the process died is taken again (a "zero-downtime" reboot:
     the experiment isolates buffer durability and is not about readings missed while powered off);
  3. ingests the rest (``EdgeNode.ingest`` + ``EdgeNode.sync`` after every 15-min record, simulated clock);
  4. drains the buffer after the outage (simulated clock advanced through the node's back-off) and
     measures the wall-clock upload time.

stdout protocol (one line each, flushed):  ``O {json}`` after the open check, ``P {json}`` after every
record, ``K {json}`` when ``--pause-at-h`` is reached (the process then waits for one line on stdin and
continues at full speed; the parent kills it a few milliseconds later, i.e. in the middle of the following
buffer writes), ``S {json}`` after every batch the server confirmed, ``D {json}`` at the end. ``--crash-after-batches K``
makes the process call ``os._exit`` right after the K-th server-confirmed batch and BEFORE the edge
acknowledges it (worst case for duplicates: the server stored the batch, the edge will send it again).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agroduet import config  # noqa: E402
from agroduet.edge.buffer import RingBuffer  # noqa: E402
from agroduet.edge.node import EdgeNode  # noqa: E402
from agroduet.edge.simulate import SensorStream, SimClock, fixture_utc_offset, load_hourly_csv  # noqa: E402
from agroduet.edge.transport import FlakyTransport, HttpTransport, MemoryTransport  # noqa: E402

UTC = timezone.utc
CRASH_EXIT = 137


def emit(tag: str, obj: dict[str, Any]) -> None:
    sys.stdout.write(f"{tag} {json.dumps(obj, separators=(',', ':'), default=str)}\n")
    sys.stdout.flush()


def build_stream(seed: int, start: datetime, hours: float, device_id: str, replay: str) -> SensorStream:
    site = config.SITES["dlg-bernburg"]
    hourly, name = None, ""
    if replay == "auto":
        path = config.FIXTURE_DIR / "weather_hourly_dlg_2024.csv"
        hourly = load_hourly_csv(path, site.timezone, fixture_utc_offset(path))
        name = path.name
    return SensorStream(site, start, hours, interval_minutes=15, seed=seed, replay=hourly, replay_name=name,
                        device_id=device_id, channels=12)


def db_files_bytes(db: Path) -> dict[str, int]:
    out = {}
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db) + suffix)
        out["db" + suffix.replace("-", "_")] = p.stat().st_size if p.exists() else 0
    out["total"] = sum(out.values())
    return out


class Probe:
    """Pass-through around the real HttpTransport: logs every server-confirmed batch; optional crash."""

    def __init__(self, inner: HttpTransport, clock: SimClock, crash_after: int | None) -> None:
        self.inner, self.clock, self.crash_after = inner, clock, crash_after
        self.confirmed_batches = 0
        self.log: list[dict[str, Any]] = []

    def send(self, events: list) -> list[str]:
        b0, r0 = self.inner.stats["body_bytes"], self.inner.stats["raw_json_bytes"]
        t0 = time.perf_counter()
        ids = self.inner.send(events)          # raises a TransportError subclass on failure
        dt = time.perf_counter() - t0
        self.confirmed_batches += 1
        resp = self.inner.last_response or {}
        rec = {"n": self.confirmed_batches, "events": len(events), "accepted": resp.get("accepted"),
               "duplicates": resp.get("duplicates"), "ms": round(dt * 1000, 2),
               "body_bytes": self.inner.stats["body_bytes"] - b0, "raw_json_bytes": self.inner.stats["raw_json_bytes"] - r0,
               "sim": self.clock.now.isoformat()}
        self.log.append(rec)
        emit("S", rec)
        if self.crash_after is not None and self.confirmed_batches >= self.crash_after:
            os._exit(CRASH_EXIT)              # abrupt: no ack, no clean-up (simulated power loss)
        return ids

    def close(self) -> None:
        self.inner.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--api", required=True)
    ap.add_argument("--device-id", required=True)
    ap.add_argument("--seed", type=int, required=True)
    ap.add_argument("--start", default="2024-05-20T00:00:00+00:00")
    ap.add_argument("--hours", type=float, default=72.0)
    ap.add_argument("--outage", default="0-72", help="outage window START-END in hours since --start")
    ap.add_argument("--ack-loss", type=float, default=0.15)
    ap.add_argument("--gzip", action="store_true")
    ap.add_argument("--capacity", type=int, default=100_000)
    ap.add_argument("--batch-size", type=int, default=500)
    ap.add_argument("--crop", default="winter_wheat")
    ap.add_argument("--replay", default="auto")
    ap.add_argument("--crash-after-batches", type=int, default=None)
    ap.add_argument("--pause-at-h", type=float, default=None,
                    help="after this many hours of data: print 'K', wait for one stdin line, then continue at full "
                         "speed (lets the parent place an external kill a few ms into the following writes)")
    ap.add_argument("--no-drain", action="store_true")
    ap.add_argument("--report", required=True)
    args = ap.parse_args(argv)

    site = config.SITES["dlg-bernburg"]
    start = datetime.fromisoformat(args.start).astimezone(UTC)
    o0, o1 = (float(x) for x in args.outage.split("-", 1))
    outage = (start + timedelta(hours=o0), start + timedelta(hours=o1))
    db = Path(args.db)
    report: dict[str, Any] = {"pid": os.getpid(), "args": vars(args)}

    # ---- 1. open (WAL recovery happens here) + integrity check ---------------------------------------
    t_open = time.perf_counter()
    buffer = RingBuffer(db, capacity=args.capacity)
    open_s = time.perf_counter() - t_open
    integrity = [r[0] for r in buffer.conn.execute("PRAGMA integrity_check").fetchall()]
    st = buffer.stats()
    devices = [args.device_id, f"{args.device_id}-lwc"]
    last_seq = {d: buffer.last_seq(d) for d in devices}
    alerts_in_db = buffer.conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0]
    pragmas = {p: buffer.conn.execute(f"PRAGMA {p}").fetchone()[0]
               for p in ("page_size", "wal_autocheckpoint", "synchronous", "journal_mode")}
    open_check = {"open_s": round(open_s, 4), "integrity_check": integrity, "stats": st, "last_seq": last_seq,
                  "invariant_ok": st["appended_total"] == st["acked_total"] + st["pending"] + st["dropped"],
                  "alerts_in_db": alerts_in_db, "db_files": db_files_bytes(db), "sqlite_pragmas": pragmas}
    report["open_check"] = open_check
    emit("O", open_check)

    clock = SimClock(start)
    http = HttpTransport(args.api, gzip=args.gzip, timeout=60.0)
    probe = Probe(http, clock, args.crash_after_batches)
    recorder = MemoryTransport(forward_to=probe)
    uplink = FlakyTransport(recorder, outages=[outage], ack_loss_rate=args.ack_loss, seed=args.seed, clock=clock)
    nodes = {d: EdgeNode(d, buffer, uplink, site.lat, site.lon, crop=args.crop, batch_size=args.batch_size,
                         clock=clock, seed=args.seed) for d in devices}
    primary = nodes[args.device_id]

    # ---- 2.+3. resume the deterministic stream and ingest ------------------------------------------
    stream = build_stream(args.seed, start, args.hours, args.device_id, args.replay)
    ordinal = {d: 0 for d in devices}
    skipped = ingested = 0
    first_new_record = None
    ingest_ms: list[float] = []
    alerts: list[str] = []
    seq_mismatch = 0
    peak = {"pending": len(buffer), "sim": None}
    sync_during_ingest = {"calls": 0, "attempted": 0, "errors": 0, "sent": 0}
    paused = False
    t_ingest0 = time.perf_counter()
    for idx, (ts, readings) in enumerate(stream):
        clock.now = ts
        for r in readings:
            ordinal[r.device_id] += 1
            if ordinal[r.device_id] <= last_seq[r.device_id]:
                skipped += 1
                continue
            node = nodes[r.device_id]
            if node.seq + 1 != ordinal[r.device_id]:
                seq_mismatch += 1
            if first_new_record is None:
                first_new_record = idx
            t0 = time.perf_counter()
            alerts += [a.alert_id for a in node.ingest(r.variable, r.value, r.unit, ts)]
            ingest_ms.append((time.perf_counter() - t0) * 1000)
            ingested += 1
        res = primary.sync()
        sync_during_ingest["calls"] += 1
        sync_during_ingest["attempted"] += 0 if res["skipped"] else 1
        sync_during_ingest["errors"] += 1 if (res["error"] and not res["skipped"]) else 0
        sync_during_ingest["sent"] += res["sent"]
        if res["pending"] >= peak["pending"]:
            peak = {"pending": res["pending"], "sim": ts.isoformat()}
        elapsed_h = (ts - start).total_seconds() / 3600 + 0.25
        emit("P", {"rec": idx, "h": round(elapsed_h, 2), "seq": {d: nodes[d].seq for d in devices},
                   "pending": res["pending"]})
        if args.pause_at_h is not None and not paused and elapsed_h >= args.pause_at_h:
            paused = True
            emit("K", {"rec": idx, "h": round(elapsed_h, 2), "seq": {d: nodes[d].seq for d in devices}})
            sys.stdin.readline()              # parent answers "go", then kills us a few ms later
    ingest_wall = time.perf_counter() - t_ingest0
    for node in nodes.values():
        alerts += [a.alert_id for a in node.flush_rules()]
    peak["db_files_at_end_of_ingest"] = db_files_bytes(db)
    report["ingest"] = {
        "first_new_record": first_new_record, "readings_skipped_already_stored": skipped,
        "readings_ingested": ingested, "seq_mismatch": seq_mismatch, "wall_s": round(ingest_wall, 4),
        "ingest_call_ms": sorted(ingest_ms), "alerts_raised_this_lifetime": alerts,
        "sync_during_ingest": sync_during_ingest, "peak_pending": peak,
    }

    # ---- 4. drain after the outage -------------------------------------------------------------------
    drain: dict[str, Any] = {"pending_before": len(buffer), "outage_end": outage[1].isoformat()}
    if not args.no_drain:
        rounds = attempts_after = failures_after = 0
        wall_upload = 0.0
        first_success = empty_at = first_attempt = None
        timeline = []
        while len(buffer) and rounds < 10_000:
            rounds += 1
            t0 = time.perf_counter()
            res = primary.sync()
            dt = time.perf_counter() - t0
            if not res["skipped"] and clock.now >= outage[1]:
                if first_attempt is None:
                    first_attempt = clock.now
                attempts_after += 1
                wall_upload += dt
                failures_after += 1 if res["error"] else 0
                timeline.append({"sim": clock.now.isoformat(), "sent": res["sent"], "pending": res["pending"],
                                 "error": res["error"], "wall_ms": round(dt * 1000, 2)})
                if res["sent"] and first_success is None:
                    first_success = clock.now
            if not len(buffer):
                empty_at = clock.now
                break
            if res["skipped"] or res["error"]:
                clock.advance(max(1.0, res["retry_in_s"] or 1.0))
        drain.update({
            "rounds": rounds, "attempts_after_outage_end": attempts_after,
            "failed_attempts_after_outage_end": failures_after,
            "first_success_sim": first_success.isoformat() if first_success else None,
            "empty_sim": empty_at.isoformat() if empty_at else None,
            "sim_first_attempt_after_outage_end_s": (first_attempt - outage[1]).total_seconds() if first_attempt else None,
            "sim_reconnect_delay_s": (first_success - outage[1]).total_seconds() if first_success else None,
            "sim_outage_end_to_empty_s": (empty_at - outage[1]).total_seconds() if empty_at else None,
            "wall_upload_s": round(wall_upload, 4),
            "timeline": timeline,
        })
    st_end = buffer.stats()
    report["drain"] = drain
    report["transport"] = {"http": dict(http.stats), "flaky": dict(uplink.counts),
                           "recorder": {"unique": len(recorder.events), "deliveries": recorder.deliveries,
                                        "duplicates": recorder.duplicates},
                           "batches": probe.log}
    report["final"] = {"stats": st_end, "last_seq": {d: nodes[d].seq for d in devices},
                       "integrity_check": [r[0] for r in buffer.conn.execute("PRAGMA integrity_check").fetchall()],
                       "invariant_ok": st_end["appended_total"] == st_end["acked_total"] + st_end["pending"] + st_end["dropped"],
                       "node_counters": {d: dict(nodes[d].counters) for d in devices}}
    buffer.close()
    http.close()
    Path(args.report).write_text(json.dumps(report, default=str), encoding="utf-8")
    emit("D", {"pending": st_end["pending"], "dropped": st_end["dropped"]})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
