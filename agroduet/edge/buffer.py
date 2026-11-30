# SPDX-License-Identifier: Apache-2.0
"""Persistent ring buffer for the AgroDuet edge node (Tier A).

The buffer is the store-and-forward core of the edge tier: every sensor reading is written to a
local SQLite database *before* anything else happens, so a reading survives network outages and
process restarts until the cloud has acknowledged it.

Design
------
* SQLite in WAL mode (``PRAGMA journal_mode=WAL``). With the default ``synchronous=NORMAL`` a
  committed transaction is durable across application crashes; after a power loss or OS crash the
  most recent transactions may roll back, but the database stays consistent (SQLite documentation,
  https://www.sqlite.org/pragma.html#pragma_synchronous). Pass ``synchronous="FULL"`` when power-loss
  durability matters more than SD-card wear and write latency.
* FIFO order is the insertion order (``pos INTEGER PRIMARY KEY AUTOINCREMENT``; positions are never
  reused, so order survives deletes and restarts).
* ``event_id`` is UNIQUE: appending the same event twice is a no-op (idempotent), acking an id twice
  deletes nothing the second time.
* Bounded capacity: when a new event would exceed ``capacity`` the *oldest* events are deleted and
  the persistent ``dropped`` counter is incremented in the same transaction.
* At-least-once delivery: :meth:`peek_batch` never removes anything; events are deleted only by
  :meth:`ack` after the transport confirmed delivery.
* Persistent counters in the ``meta`` table make loss accounting auditable:
  ``appended_total == acked_total + len(buffer) + dropped`` holds at every commit.
* The ``meta`` table also stores the last sequence number per device (so ``EdgeEvent.seq`` keeps
  increasing across restarts) and small JSON state blobs (e.g. local alert-rule state).
* Local alerts raised on the edge are kept in an ``alerts`` table (bounded, newest kept).

The class is thread-safe within one process (one connection guarded by a lock) and several
processes may open the same file (SQLite WAL allows concurrent readers and one writer; counters are
re-read inside every write transaction rather than cached).
"""
from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..models import EdgeAlert, EdgeEvent

__all__ = ["RingBuffer", "to_utc"]

SCHEMA_VERSION = 1
_SQL_CHUNK = 500  # ids per IN (...) clause, well below SQLite's variable limit

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    pos       INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id  TEXT    NOT NULL UNIQUE,
    device_id TEXT    NOT NULL,
    seq       INTEGER NOT NULL,
    ts        TEXT    NOT NULL,
    body      TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value
);
CREATE TABLE IF NOT EXISTS alerts (
    pos       INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_id  TEXT NOT NULL UNIQUE,
    device_id TEXT NOT NULL,
    ts        TEXT NOT NULL,
    body      TEXT NOT NULL
);
"""

_COUNTERS = ("size", "dropped", "appended_total", "acked_total", "duplicate_appends")


def to_utc(ts: datetime) -> datetime:
    """Return ``ts`` as a timezone-aware UTC datetime (naive input is interpreted as UTC)."""
    if ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc)


def _ts_key(ts: datetime) -> str:
    """Fixed-width UTC string so that lexical order equals chronological order."""
    return to_utc(ts).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_ts_key(text: str | None) -> datetime | None:
    if text is None:
        return None
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)


class RingBuffer:
    """Bounded, persistent FIFO of :class:`~agroduet.models.EdgeEvent` backed by SQLite (WAL).

    Args:
        path: SQLite file path (parent directories are created). ``":memory:"`` works for quick
            experiments but is obviously not persistent and cannot use WAL.
        capacity: maximum number of un-acknowledged events kept; older ones are dropped (counted).
        synchronous: SQLite ``PRAGMA synchronous`` level (``"NORMAL"`` or ``"FULL"``).
        max_alerts: number of local alerts retained in the ``alerts`` table.
    """

    def __init__(self, path: str | Path, capacity: int = 100_000, *, synchronous: str = "NORMAL",
                 max_alerts: int = 10_000) -> None:
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        if synchronous.upper() not in {"OFF", "NORMAL", "FULL", "EXTRA"}:
            raise ValueError(f"invalid synchronous level: {synchronous!r}")
        self.path = str(path)
        self.capacity = int(capacity)
        self.max_alerts = int(max_alerts)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = sqlite3.connect(
            self.path, timeout=30.0, isolation_level=None, check_same_thread=False)
        conn = self._conn
        self.journal_mode = str(conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]).lower()
        conn.execute(f"PRAGMA synchronous={synchronous.upper()}")
        conn.executescript(_SCHEMA)
        with self._tx() as c:
            c.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)",
                      (SCHEMA_VERSION,))
            for name in _COUNTERS:
                c.execute("INSERT OR IGNORE INTO meta(key, value) VALUES (?, 0)", (name,))
            # Self-check: the cached size must equal the real row count (cheap, once per open).
            real = c.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            c.execute("UPDATE meta SET value = ? WHERE key = 'size'", (real,))
            # A smaller capacity on reopen is enforced immediately (oldest dropped, counted).
            self._enforce_capacity(c, real)

    # ------------------------------------------------------------------ internals
    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("RingBuffer is closed")
        return self._conn

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        """``BEGIN IMMEDIATE`` ... ``COMMIT`` (rollback on any exception)."""
        with self._lock:
            conn = self.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

    @staticmethod
    def _counter(c: sqlite3.Connection, name: str) -> int:
        row = c.execute("SELECT value FROM meta WHERE key = ?", (name,)).fetchone()
        return int(row[0]) if row and row[0] is not None else 0

    @staticmethod
    def _add(c: sqlite3.Connection, name: str, delta: int) -> None:
        if delta:
            c.execute("UPDATE meta SET value = value + ? WHERE key = ?", (delta, name))

    def _enforce_capacity(self, c: sqlite3.Connection, size: int) -> int:
        """Drop the oldest events above capacity; returns the number dropped."""
        overflow = size - self.capacity
        if overflow <= 0:
            return 0
        c.execute("DELETE FROM events WHERE pos IN (SELECT pos FROM events ORDER BY pos LIMIT ?)",
                  (overflow,))
        self._add(c, "size", -overflow)
        self._add(c, "dropped", overflow)
        return overflow

    @staticmethod
    def _row(ev: EdgeEvent) -> tuple[str, str, int, str, str]:
        return (ev.event_id, ev.device_id, int(ev.seq), _ts_key(ev.ts), ev.model_dump_json())

    # ------------------------------------------------------------------ public API
    def append(self, ev: EdgeEvent, *, state: Mapping[str, Any] | None = None,
               alerts: Sequence[EdgeAlert] = ()) -> None:
        """Persist one event (idempotent on ``event_id``); drops the oldest event if full.

        ``state`` (small JSON values, see :meth:`set_state`) and local ``alerts`` are written in the
        same transaction, so rule state and buffered data can never diverge after a crash.
        """
        self.append_many((ev,), state=state, alerts=alerts)

    def append_many(self, events: Iterable[EdgeEvent], *, state: Mapping[str, Any] | None = None,
                    alerts: Sequence[EdgeAlert] = ()) -> int:
        """Persist several events in one transaction; returns the number of *new* events stored."""
        rows = [self._row(ev) for ev in events]
        if not rows and not state and not alerts:
            return 0
        last_seq: dict[str, int] = {}
        for _, device_id, seq, _, _ in rows:
            last_seq[device_id] = max(seq, last_seq.get(device_id, 0))
        with self._tx() as c:
            inserted = 0
            for row in rows:
                inserted += c.execute(
                    "INSERT OR IGNORE INTO events(event_id, device_id, seq, ts, body) "
                    "VALUES (?, ?, ?, ?, ?)", row).rowcount
            for device_id, seq in last_seq.items():
                c.execute(
                    "INSERT INTO meta(key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = MAX(value, excluded.value)",
                    (f"last_seq:{device_id}", seq))
            self._add(c, "size", inserted)
            self._add(c, "appended_total", inserted)
            self._add(c, "duplicate_appends", len(rows) - inserted)
            self._enforce_capacity(c, self._counter(c, "size"))
            for key, value in (state or {}).items():
                self._put_state(c, key, value)
            if alerts:
                self._put_alerts(c, alerts)
        return inserted

    def peek_batch(self, n: int = 500) -> list[EdgeEvent]:
        """Return up to ``n`` oldest un-acknowledged events (FIFO) without removing them."""
        if n <= 0:
            return []
        with self._lock:
            rows = self.conn.execute("SELECT body FROM events ORDER BY pos LIMIT ?", (n,)).fetchall()
        return [EdgeEvent.model_validate_json(r[0]) for r in rows]

    def ack(self, event_ids: Sequence[str]) -> int:
        """Delete acknowledged events; returns how many were actually removed (idempotent)."""
        ids = list(dict.fromkeys(event_ids))
        if not ids:
            return 0
        with self._tx() as c:
            removed = 0
            for i in range(0, len(ids), _SQL_CHUNK):
                chunk = ids[i:i + _SQL_CHUNK]
                marks = ",".join("?" * len(chunk))
                removed += c.execute(f"DELETE FROM events WHERE event_id IN ({marks})", chunk).rowcount
            self._add(c, "size", -removed)
            self._add(c, "acked_total", removed)
        return removed

    def __len__(self) -> int:
        with self._lock:
            return self._counter(self.conn, "size")

    @property
    def dropped(self) -> int:
        """Persistent number of events discarded because the buffer was full."""
        with self._lock:
            return self._counter(self.conn, "dropped")

    @property
    def oldest_ts(self) -> datetime | None:
        """Timestamp of the oldest pending event (``None`` when empty)."""
        with self._lock:
            return _parse_ts_key(self.conn.execute("SELECT MIN(ts) FROM events").fetchone()[0])

    @property
    def newest_ts(self) -> datetime | None:
        """Timestamp of the newest pending event (``None`` when empty)."""
        with self._lock:
            return _parse_ts_key(self.conn.execute("SELECT MAX(ts) FROM events").fetchone()[0])

    def contains(self, event_id: str) -> bool:
        """True if ``event_id`` is still pending."""
        with self._lock:
            return self.conn.execute("SELECT 1 FROM events WHERE event_id = ?",
                                     (event_id,)).fetchone() is not None

    def stats(self) -> dict[str, Any]:
        """Counters for monitoring and loss accounting."""
        with self._lock:
            c = self.conn
            out: dict[str, Any] = {name: self._counter(c, name) for name in _COUNTERS}
        out["pending"] = out.pop("size")
        out["capacity"] = self.capacity
        out["journal_mode"] = self.journal_mode
        oldest, newest = self.oldest_ts, self.newest_ts
        out["oldest_ts"] = oldest.isoformat() if oldest else None
        out["newest_ts"] = newest.isoformat() if newest else None
        return out

    # ---- per-device sequence numbers and small state blobs
    def last_seq(self, device_id: str) -> int:
        """Highest ``seq`` ever appended for ``device_id`` (0 if none); survives acks and restarts."""
        with self._lock:
            row = self.conn.execute("SELECT value FROM meta WHERE key = ?",
                                    (f"last_seq:{device_id}",)).fetchone()
        return int(row[0]) if row else 0

    def get_state(self, key: str) -> Any:
        """Return a JSON value stored with :meth:`set_state` (``None`` if missing)."""
        with self._lock:
            row = self.conn.execute("SELECT value FROM meta WHERE key = ?",
                                    (f"state:{key}",)).fetchone()
        return json.loads(row[0]) if row else None

    def set_state(self, key: str, value: Any) -> None:
        """Persist a small JSON-serialisable value (e.g. local rule state)."""
        with self._tx() as c:
            self._put_state(c, key, value)

    @staticmethod
    def _put_state(c: sqlite3.Connection, key: str, value: Any) -> None:
        c.execute("INSERT INTO meta(key, value) VALUES (?, ?) "
                  "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                  (f"state:{key}", json.dumps(value, separators=(",", ":"))))

    # ---- local alerts
    def record_alerts(self, alerts: Iterable[EdgeAlert]) -> int:
        """Store local alerts (idempotent on ``alert_id``); keeps the newest ``max_alerts``."""
        alerts = list(alerts)
        if not alerts:
            return 0
        with self._tx() as c:
            return self._put_alerts(c, alerts)

    def _put_alerts(self, c: sqlite3.Connection, alerts: Sequence[EdgeAlert]) -> int:
        inserted = 0
        for a in alerts:
            inserted += c.execute("INSERT OR IGNORE INTO alerts(alert_id, device_id, ts, body) "
                                  "VALUES (?, ?, ?, ?)",
                                  (a.alert_id, a.device_id, _ts_key(a.ts), a.model_dump_json())).rowcount
        c.execute("DELETE FROM alerts WHERE pos <= (SELECT MAX(pos) FROM alerts) - ?", (self.max_alerts,))
        return inserted

    def recent_alerts(self, device_id: str | None = None, limit: int = 100) -> list[EdgeAlert]:
        """Newest local alerts first (optionally for one device)."""
        sql = "SELECT body FROM alerts"
        args: list[Any] = []
        if device_id is not None:
            sql += " WHERE device_id = ?"
            args.append(device_id)
        sql += " ORDER BY ts DESC, pos DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            rows = self.conn.execute(sql, args).fetchall()
        return [EdgeAlert.model_validate_json(r[0]) for r in rows]

    # ---- lifecycle
    def close(self) -> None:
        """Close the connection (safe to call twice)."""
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> "RingBuffer":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __repr__(self) -> str:
        state = "closed" if self._conn is None else f"pending={len(self)}"
        return f"RingBuffer({self.path!r}, capacity={self.capacity}, {state})"
