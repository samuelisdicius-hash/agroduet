# SPDX-License-Identifier: Apache-2.0
"""SQLite persistence of the AgroDuet API (edge events, edge alerts, scouting observations).

* Idempotent writes: ``edge_events`` on ``event_id``, ``edge_alerts`` on ``alert_id`` and
  ``observations`` on ``client_id`` (primary keys + ``INSERT OR IGNORE``), so at-least-once delivery
  from edge nodes (ring buffer replay after outages) and the PWA offline outbox never duplicates rows.
* The first write of an id wins; a later write with the same id is reported as a duplicate.
  Exception: an alert first computed in the cloud (``triggered_locally = 0``) is upgraded to
  ``triggered_locally = 1`` when the edge node reports the same alert id.
* ``edge_rule_state`` keeps the state of the cloud copy of each device's edge rule engine
  (:class:`agroduet.edge.rules.RuleEngine` ``state_dict`` / ``slot_state`` as JSON), so the cloud
  continues alert episodes across upload batches exactly like the edge node does, plus an
  evaluation watermark (``last_rowid``: the newest stored event of the device that the engine has
  processed). Engine state, watermark and the resulting cloud alerts are written in ONE transaction
  (:meth:`Store.commit_rule_evaluation`), so a failed or interrupted evaluation is simply repeated
  from the watermark on the next upload (at-least-once evaluation; alert ids are deterministic).
* WAL journal, one short-lived connection per operation (safe with FastAPI's thread pool).
* Timestamps are stored as UTC ISO-8601 strings with a fixed format so that they sort correctly.
"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from ..models import EdgeAlert, EdgeEvent, Observation

__all__ = ["Store", "to_utc_text"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS edge_events (
    event_id    TEXT PRIMARY KEY,
    device_id   TEXT NOT NULL,
    seq         INTEGER NOT NULL,
    ts          TEXT NOT NULL,
    variable    TEXT NOT NULL,
    value       REAL NOT NULL,
    unit        TEXT NOT NULL,
    lat         REAL,
    lon         REAL,
    qc          TEXT NOT NULL,
    received_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_edge_events_device_ts ON edge_events (device_id, ts);
CREATE INDEX IF NOT EXISTS ix_edge_events_device_seq ON edge_events (device_id, seq);
CREATE TABLE IF NOT EXISTS edge_alerts (
    alert_id          TEXT PRIMARY KEY,
    device_id         TEXT NOT NULL,
    ts                TEXT NOT NULL,
    kind              TEXT NOT NULL,
    target            TEXT,
    level             TEXT NOT NULL,
    message_key       TEXT NOT NULL,
    triggered_locally INTEGER NOT NULL,
    received_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_edge_alerts_device_ts ON edge_alerts (device_id, ts);
CREATE TABLE IF NOT EXISTS observations (
    client_id   TEXT PRIMARY KEY,
    field_id    TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    kind        TEXT NOT NULL,
    payload     TEXT NOT NULL,
    received_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_observations_field ON observations (field_id, observed_at);
CREATE TABLE IF NOT EXISTS edge_rule_state (
    device_id   TEXT PRIMARY KEY,
    crop        TEXT,
    state       TEXT NOT NULL,
    slot        TEXT,
    updated_at  TEXT NOT NULL,
    last_rowid  INTEGER
);
"""
_EVENT_COLUMNS = "event_id, device_id, seq, ts, variable, value, unit, lat, lon, qc"


def to_utc_text(ts: datetime) -> str:
    """Fixed-format UTC text (naive datetimes are taken as UTC, as the data model specifies)."""
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _now_text() -> str:
    return to_utc_text(datetime.now(timezone.utc))


def _from_text(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)


class Store:
    """SQLite store for the API; creates the schema on first use."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript(_SCHEMA)
            cols = {r["name"] for r in con.execute("PRAGMA table_info(edge_rule_state)").fetchall()}
            if "last_rowid" not in cols:
                # Store created before the watermark existed (v0.1.0 development databases): the old
                # code evaluated every event when it was stored, so all stored events count as processed.
                con.execute("ALTER TABLE edge_rule_state ADD COLUMN last_rowid INTEGER")
                con.execute("UPDATE edge_rule_state SET last_rowid = (SELECT MAX(e.rowid) FROM edge_events e"
                            " WHERE e.device_id = edge_rule_state.device_id)")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        con = sqlite3.connect(self.path, timeout=30.0)
        con.row_factory = sqlite3.Row
        try:
            con.execute("PRAGMA busy_timeout=30000")
            con.execute("PRAGMA synchronous=NORMAL")
            with con:  # transaction: commit on success, rollback on error
                yield con
        finally:
            con.close()

    # ------------------------------------------------------------------------------- edge events
    def add_events(self, events: Iterable[EdgeEvent]) -> tuple[list[EdgeEvent], int]:
        """Insert events; return (newly stored events, number of duplicates).

        Only an ``event_id`` that is already stored counts as a duplicate. Any other failed insert (for
        example a constraint violation) raises instead of being reported as a duplicate, because an
        edge node deletes acknowledged events from its buffer.
        """
        accepted: list[EdgeEvent] = []
        duplicates = 0
        received = _now_text()
        with self._connect() as con:
            for ev in events:
                try:
                    con.execute(
                        "INSERT INTO edge_events (event_id, device_id, seq, ts, variable, value, unit, lat, lon,"
                        " qc, received_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (ev.event_id, ev.device_id, int(ev.seq), to_utc_text(ev.ts), ev.variable, float(ev.value),
                         ev.unit, ev.lat, ev.lon, ev.qc, received),
                    )
                except sqlite3.IntegrityError:
                    exists = con.execute("SELECT 1 FROM edge_events WHERE event_id = ?", (ev.event_id,)).fetchone()
                    if exists is None:
                        raise
                    duplicates += 1
                    continue
                accepted.append(ev)
        return accepted, duplicates

    def events(self, device_id: str, start: datetime | None = None, end: datetime | None = None,
               limit: int = 50_000) -> list[EdgeEvent]:
        """Stored events of one device in ``[start, end]`` ordered by (ts, seq)."""
        sql = "SELECT * FROM edge_events WHERE device_id = ?"
        args: list[object] = [device_id]
        if start is not None:
            sql += " AND ts >= ?"
            args.append(to_utc_text(start))
        if end is not None:
            sql += " AND ts <= ?"
            args.append(to_utc_text(end))
        sql += " ORDER BY ts, seq LIMIT ?"
        args.append(int(limit))
        with self._connect() as con:
            rows = con.execute(sql, args).fetchall()
        return [EdgeEvent(event_id=r["event_id"], device_id=r["device_id"], seq=r["seq"], ts=_from_text(r["ts"]),
                          variable=r["variable"], value=r["value"], unit=r["unit"], lat=r["lat"], lon=r["lon"],
                          qc=r["qc"]) for r in rows]

    def events_after(self, device_id: str, after_rowid: int | None, limit: int = 5_000
                     ) -> list[tuple[int, EdgeEvent]]:
        """``(rowid, event)`` of the next ``limit`` stored events of a device with ``rowid > after_rowid``
        (all events if ``after_rowid`` is None), in the order they were stored."""
        sql = f"SELECT rowid, {_EVENT_COLUMNS} FROM edge_events WHERE device_id = ?"  # noqa: S608 - fixed names
        args: list[object] = [device_id]
        if after_rowid is not None:
            sql += " AND rowid > ?"
            args.append(int(after_rowid))
        sql += " ORDER BY rowid LIMIT ?"
        args.append(int(limit))
        with self._connect() as con:
            rows = con.execute(sql, args).fetchall()
        return [(int(r["rowid"]), EdgeEvent(event_id=r["event_id"], device_id=r["device_id"], seq=r["seq"],
                                            ts=_from_text(r["ts"]), variable=r["variable"], value=r["value"],
                                            unit=r["unit"], lat=r["lat"], lon=r["lon"], qc=r["qc"]))
                for r in rows]

    def count_events(self, device_id: str | None = None) -> int:
        with self._connect() as con:
            if device_id is None:
                return int(con.execute("SELECT COUNT(*) FROM edge_events").fetchone()[0])
            return int(con.execute("SELECT COUNT(*) FROM edge_events WHERE device_id = ?", (device_id,)).fetchone()[0])

    # ------------------------------------------------------------------------------- edge alerts
    @staticmethod
    def _insert_alerts(con: sqlite3.Connection, alerts: Iterable[EdgeAlert]) -> tuple[int, int]:
        accepted = duplicates = 0
        received = _now_text()
        for al in alerts:
            cur = con.execute(
                "INSERT OR IGNORE INTO edge_alerts (alert_id, device_id, ts, kind, target, level, message_key,"
                " triggered_locally, received_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (al.alert_id, al.device_id, to_utc_text(al.ts), al.kind, al.target, al.level, al.message_key,
                 1 if al.triggered_locally else 0, received),
            )
            if cur.rowcount == 1:
                accepted += 1
                continue
            duplicates += 1
            if al.triggered_locally:
                con.execute("UPDATE edge_alerts SET triggered_locally = 1 WHERE alert_id = ?", (al.alert_id,))
        return accepted, duplicates

    def add_alerts(self, alerts: Iterable[EdgeAlert]) -> tuple[int, int]:
        """Insert alerts; return (accepted, duplicates). An edge report upgrades a cloud-computed alert."""
        with self._connect() as con:
            return self._insert_alerts(con, alerts)

    def alerts(self, device_id: str | None = None, since: datetime | None = None, limit: int = 200) -> list[EdgeAlert]:
        """Alerts, newest first."""
        sql = "SELECT * FROM edge_alerts WHERE 1 = 1"
        args: list[object] = []
        if device_id:
            sql += " AND device_id = ?"
            args.append(device_id)
        if since is not None:
            sql += " AND ts >= ?"
            args.append(to_utc_text(since))
        sql += " ORDER BY ts DESC, alert_id LIMIT ?"
        args.append(int(limit))
        with self._connect() as con:
            rows = con.execute(sql, args).fetchall()
        return [EdgeAlert(alert_id=r["alert_id"], device_id=r["device_id"], ts=_from_text(r["ts"]), kind=r["kind"],
                          target=r["target"], level=r["level"], message_key=r["message_key"],
                          triggered_locally=bool(r["triggered_locally"])) for r in rows]

    # ------------------------------------------------------------------------------- observations
    def add_observation(self, obs: Observation) -> bool:
        """Store a scouting observation; False if its ``client_id`` was already stored."""
        with self._connect() as con:
            cur = con.execute(
                "INSERT OR IGNORE INTO observations (client_id, field_id, observed_at, kind, payload, received_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (obs.client_id, obs.field_id, to_utc_text(obs.observed_at), obs.kind, obs.model_dump_json(),
                 _now_text()),
            )
            return cur.rowcount == 1

    def observations(self, field_id: str | None = None, limit: int = 500) -> list[Observation]:
        """Observations, newest first."""
        sql = "SELECT payload FROM observations"
        args: list[object] = []
        if field_id:
            sql += " WHERE field_id = ?"
            args.append(field_id)
        sql += " ORDER BY observed_at DESC, client_id LIMIT ?"
        args.append(int(limit))
        with self._connect() as con:
            rows = con.execute(sql, args).fetchall()
        return [Observation.model_validate(json.loads(r["payload"])) for r in rows]

    # ------------------------------------------------------------------------------- rule state
    def rule_state(self, device_id: str) -> tuple[str | None, dict | None, dict | None, int | None] | None:
        """``(crop, state_dict, slot_state, last_rowid)`` of the cloud rule engine of a device, or None."""
        with self._connect() as con:
            row = con.execute("SELECT crop, state, slot, last_rowid FROM edge_rule_state WHERE device_id = ?",
                              (device_id,)).fetchone()
        if row is None:
            return None
        return (row["crop"], json.loads(row["state"]), (json.loads(row["slot"]) if row["slot"] else None),
                None if row["last_rowid"] is None else int(row["last_rowid"]))

    def save_rule_state(self, device_id: str, crop: str | None, state: dict, slot: dict | None,
                        last_rowid: int | None = None) -> None:
        """Insert or replace the cloud rule-engine state (and evaluation watermark) of a device."""
        self.commit_rule_evaluation(device_id, crop, state, slot, last_rowid, ())

    def commit_rule_evaluation(self, device_id: str, crop: str | None, state: dict, slot: dict | None,
                               last_rowid: int | None, alerts: Iterable[EdgeAlert]) -> int:
        """Store cloud alerts, engine state and watermark atomically; return the number of new alerts."""
        with self._connect() as con:
            accepted, _ = self._insert_alerts(con, alerts)
            con.execute(
                "INSERT OR REPLACE INTO edge_rule_state (device_id, crop, state, slot, updated_at, last_rowid)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (device_id, crop, json.dumps(state), json.dumps(slot) if slot is not None else None, _now_text(),
                 last_rowid),
            )
        return accepted

    def stats(self) -> dict[str, int]:
        with self._connect() as con:
            return {t: int(con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])  # noqa: S608 - fixed names
                    for t in ("edge_events", "edge_alerts", "observations")}
