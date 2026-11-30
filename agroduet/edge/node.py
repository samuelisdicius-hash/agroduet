# SPDX-License-Identifier: Apache-2.0
"""AgroDuet edge node (Tier A, Raspberry-Pi-class): ingest -> local rules -> buffer -> sync.

``EdgeNode.ingest`` turns one sensor reading into an :class:`~agroduet.models.EdgeEvent`
(UUID-4 ``event_id``, per-device monotonically increasing ``seq``), evaluates the local alert rules
(:mod:`agroduet.edge.rules`) **without any cloud round-trip**, and stores event, rule state and
alerts atomically in the persistent :class:`~agroduet.edge.buffer.RingBuffer`.

``EdgeNode.sync`` forwards the oldest buffered events in batches through a
:class:`~agroduet.edge.transport.Transport` and deletes them only after the receiver confirmed them
(at-least-once). After a failed attempt the node waits ``base * 2**(failures-1)`` seconds (capped,
with +-jitter) before it tries again; calls in between return immediately. A call that made progress
(at least one event of the call was acknowledged) before it failed restarts the back-off at ``base``:
the uplink works again, so a lost acknowledgement after a long outage no longer keeps the next attempt
at the cap (fix of defect D5, 2026-11-30).

Command line (simulation; real sensor drivers are hardware specific and not part of the lab
prototype)::

    python -m agroduet.edge.node --simulate --hours 72 --outage 24-60 --api http://127.0.0.1:8000
    python -m agroduet.edge.node --simulate --hours 72 --outage 24-60 --restart-at 42   # in-memory receiver
    python -m agroduet.edge.node --status --db .cache/edge/dlg-edge-01.sqlite
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import uuid
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from ..models import EdgeAlert, EdgeEvent
from .buffer import RingBuffer, to_utc
from .rules import RuleEngine, normalize_reading
from .transport import Transport, TransportError

__all__ = ["EdgeNode", "main"]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class EdgeNode:
    """One logical sensor device on the edge gateway.

    Args:
        device_id: stable device identifier (used as IoTO ``key`` and MQTT topic segment).
        buffer: persistent ring buffer (several nodes of one gateway may share it).
        transport: uplink; ``None`` = offline-only operation (alerts still work).
        lat, lon: device coordinates copied into every event (IoTO-compatible payloads).
        crop: optional crop id; restricts infection rules to diseases of that crop.
        batch_size: events per transport call.
        backoff_base_s, backoff_max_s, backoff_jitter: exponential backoff after failed syncs.
        clock: returns "now" as aware UTC datetime (inject a simulated clock for replays).
        seed: RNG seed for the backoff jitter (reproducible simulations).
        rules: custom :class:`RuleEngine` (defaults to the built-in heuristic rules).
    """

    def __init__(self, device_id: str, buffer: RingBuffer, transport: Transport | None = None,
                 lat: float | None = None, lon: float | None = None, *, crop: str | None = None,
                 batch_size: int = 500, backoff_base_s: float = 2.0, backoff_max_s: float = 300.0,
                 backoff_jitter: float = 0.1, clock: Callable[[], datetime] | None = None,
                 seed: int | None = None, rules: RuleEngine | None = None) -> None:
        if not device_id:
            raise ValueError("device_id must not be empty")
        if batch_size < 1:
            raise ValueError("batch_size must be >= 1")
        self.device_id = device_id
        self.buffer = buffer
        self.transport = transport
        self.lat, self.lon = lat, lon
        self.batch_size = batch_size
        self.backoff_base_s = backoff_base_s
        self.backoff_max_s = backoff_max_s
        self.backoff_jitter = backoff_jitter
        self._clock = clock or _utcnow
        self._rng = random.Random(seed)
        self._state_key = f"rules:{device_id}"
        self._slot_key = f"rules_slot:{device_id}"
        self.rules = rules or RuleEngine(device_id, crop=crop)
        self._reload_rule_state()
        self._seq = buffer.last_seq(device_id)
        self._failures = 0
        self._next_attempt: datetime | None = None
        self._online: bool | None = None
        self.last_error: str | None = None
        self.counters: dict[str, int] = {"ingested": 0, "alerts": 0, "sync_calls": 0,
                                         "sync_attempts": 0, "sync_failures": 0, "sent": 0}

    # ------------------------------------------------------------------ ingest
    @property
    def seq(self) -> int:
        """Sequence number of the last ingested event of this device."""
        return self._seq

    def ingest(self, variable: str, value: float, unit: str, ts: datetime) -> list[EdgeAlert]:
        """Buffer one reading and evaluate the local rules; returns alerts raised by it.

        The value is converted to the canonical unit where a conversion is known and gets a QC
        flag (``ok``/``suspect``/``bad``, see :func:`agroduet.edge.rules.normalize_reading`).
        Naive timestamps are interpreted as UTC.

        Raises:
            ValueError: unknown variable or non-finite value (nothing is stored).
        """
        value, unit, qc = normalize_reading(variable, value, unit)
        seq = self._seq + 1
        ev = EdgeEvent(event_id=str(uuid.uuid4()), device_id=self.device_id, seq=seq, ts=to_utc(ts),
                       variable=variable, value=value, unit=unit, lat=self.lat, lon=self.lon, qc=qc)
        alerts = self.rules.update(ev)
        try:
            # event, rule state and alerts are committed in ONE transaction
            self.buffer.append(ev, state=self._rule_state(), alerts=alerts)
        except BaseException:
            self._reload_rule_state()   # keep memory consistent with the last committed state
            raise
        self.rules.dirty = False
        self._seq = seq
        self.counters["ingested"] += 1
        self.counters["alerts"] += len(alerts)
        return alerts

    def _rule_state(self) -> dict[str, Any]:
        state: dict[str, Any] = {self._slot_key: self.rules.slot_state()}
        if self.rules.dirty:          # large part only when episodes/history changed
            state[self._state_key] = self.rules.state_dict()
        return state

    def _reload_rule_state(self) -> None:
        self.rules.load_state(self.buffer.get_state(self._state_key), self.buffer.get_state(self._slot_key))

    def flush_rules(self) -> list[EdgeAlert]:
        """Evaluate the currently open rule slot (end of a replay / orderly shutdown)."""
        alerts = self.rules.flush()
        self.buffer.append_many((), state=self._rule_state(), alerts=alerts)
        self.rules.dirty = False
        self.counters["alerts"] += len(alerts)
        return alerts

    def alerts(self, limit: int = 100) -> list[EdgeAlert]:
        """Most recent local alerts of this device (persisted in the buffer database)."""
        return self.buffer.recent_alerts(self.device_id, limit=limit)

    # ------------------------------------------------------------------ sync
    def _backoff_delay(self) -> float:
        delay = min(self.backoff_max_s, self.backoff_base_s * 2 ** max(0, self._failures - 1))
        if self.backoff_jitter:
            delay *= 1.0 + self._rng.uniform(-self.backoff_jitter, self.backoff_jitter)
        return max(0.0, delay)

    def sync(self, max_batches: int = 100) -> dict[str, Any]:
        """Send up to ``max_batches`` batches if the backoff window allows it.

        Returns ``{"sent", "pending", "online", "batches", "skipped", "error", "retry_in_s",
        "dropped"}``. ``online`` is ``True`` iff the most recent transport attempt succeeded (a
        node that has not sent anything yet reports ``False``: connectivity is unconfirmed).
        """
        self.counters["sync_calls"] += 1
        now = self._clock()
        out: dict[str, Any] = {"sent": 0, "pending": 0, "online": False, "batches": 0,
                               "skipped": False, "error": None, "retry_in_s": None, "dropped": 0}
        if self.transport is None:
            out.update(skipped=True, error="no transport configured")
        elif self._next_attempt is not None and now < self._next_attempt:
            out.update(skipped=True, retry_in_s=(self._next_attempt - now).total_seconds(),
                       error=self.last_error)
        else:
            error: Exception | None = None
            attempted = False
            for _ in range(max_batches):
                batch = self.buffer.peek_batch(self.batch_size)
                if not batch:
                    break
                attempted = True
                self.counters["sync_attempts"] += 1
                try:
                    confirmed = self.transport.send(batch)
                except TransportError as exc:
                    error = exc
                    break
                except Exception as exc:  # a buggy transport must not kill the node loop
                    error = TransportError(f"unexpected transport failure: {exc!r}")
                    break
                wanted = {ev.event_id for ev in batch}
                confirmed = [eid for eid in confirmed if eid in wanted]
                out["sent"] += self.buffer.ack(confirmed)
                out["batches"] += 1
                if len(set(confirmed)) < len(batch):
                    error = TransportError(f"receiver confirmed {len(set(confirmed))}/{len(batch)} events")
                    break
            if attempted and error is None:
                self._failures, self._next_attempt, self.last_error = 0, None, None
                self._online = True
            elif error is not None:
                # Progress in this call (earlier batches acknowledged) shows that the uplink works again:
                # restart the back-off at its base instead of growing it towards the cap (fix of D5).
                self._failures = 1 if out["sent"] > 0 else self._failures + 1
                self.counters["sync_failures"] += 1
                delay = self._backoff_delay()
                self._next_attempt = now + timedelta(seconds=delay)
                self._online = False
                self.last_error = f"{type(error).__name__}: {error}"
                out.update(error=self.last_error, retry_in_s=delay)
        out["online"] = self._online is True
        out["pending"] = len(self.buffer)
        out["dropped"] = self.buffer.dropped
        self.counters["sent"] += out["sent"]
        return out

    @property
    def next_attempt(self) -> datetime | None:
        """Earliest time the next sync attempt is allowed (``None`` = now)."""
        return self._next_attempt

    def status(self) -> dict[str, Any]:
        """Monitoring snapshot (JSON-serialisable)."""
        oldest = self.buffer.oldest_ts
        return {
            "device_id": self.device_id, "seq": self._seq, "pending": len(self.buffer),
            "dropped": self.buffer.dropped, "online": self._online, "failures": self._failures,
            "next_attempt": self._next_attempt.isoformat() if self._next_attempt else None,
            "oldest_pending": oldest.isoformat() if oldest else None, "last_error": self.last_error,
            "counters": dict(self.counters),
        }


# ====================================================================================== CLI
def _parse_window(text: str) -> tuple[float, float]:
    try:
        a, b = (float(x) for x in text.split("-", 1))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected START-END in hours, got {text!r}") from exc
    if b <= a:
        raise argparse.ArgumentTypeError("outage end must be after start")
    return a, b


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m agroduet.edge.node",
                                description="AgroDuet edge node (Tier A) - simulation and status tool.")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--simulate", action="store_true",
                      help="run a synthetic (or replayed) sensor stream through a real EdgeNode")
    mode.add_argument("--status", action="store_true", help="print the buffer statistics of --db")
    p.add_argument("--hours", type=float, default=72.0, help="simulated duration (default 72)")
    p.add_argument("--interval", type=int, default=15, help="sensor interval in minutes (default 15)")
    p.add_argument("--outage", type=_parse_window, action="append", default=None,
                   help="uplink outage window in hours since start, e.g. 24-60 (repeatable)")
    p.add_argument("--restart-at", type=float, default=None,
                   help="simulate a process restart at this hour (buffer/node re-opened from disk)")
    p.add_argument("--api", default=None,
                   help="AgroDuet API origin; events are POSTed to {api}/api/v1/edge/events")
    p.add_argument("--gzip", action="store_true", help="gzip HTTP request bodies")
    p.add_argument("--mqtt", default=None, metavar="HOST[:PORT]",
                   help="publish over MQTT instead (QoS 1, topic agroduet/{device_id}/events)")
    p.add_argument("--mqtt-tls", action="store_true",
                   help="MQTT over TLS (default port 8883; also AGRODUET_MQTT_TLS=1). Credentials "
                        "(AGRODUET_MQTT_USERNAME/PASSWORD) are refused without TLS unless the broker is local")
    p.add_argument("--mqtt-ca", default=None, metavar="FILE",
                   help="CA bundle of a private broker CA (also AGRODUET_MQTT_CA)")
    p.add_argument("--ioto", action="store_true",
                   help="send to the NOSTRADAMUS IoT Observatory (NOSTRADAMUS_IOTO_* environment)")
    p.add_argument("--device-id", default="dlg-edge-01")
    p.add_argument("--site", default="dlg-bernburg", help="site id from agroduet.config.SITES")
    p.add_argument("--crop", default="winter_wheat")
    p.add_argument("--start", default=None,
                   help="simulation start (ISO date/time, UTC); default 2024-05-20T00:00Z")
    p.add_argument("--replay", default="auto",
                   help="hourly CSV in the contract format to replay ('auto' = "
                        "tests/fixtures/weather_hourly_dlg_2024.csv if present, 'none' = synthetic)")
    p.add_argument("--replay-utc-offset", type=float, default=None,
                   help="fixed UTC offset (hours) of the CSV's local time; default: from "
                        "weather_fixtures_meta.json if listed there, else the site's time zone")
    p.add_argument("--channels", type=int, choices=(11, 12), default=12,
                   help="12 = 11 station variables + lower-canopy leaf-wetness sensor (2nd device)")
    p.add_argument("--db", default=None, help="SQLite buffer file (default: temporary file)")
    p.add_argument("--capacity", type=int, default=100_000)
    p.add_argument("--batch-size", type=int, default=500)
    p.add_argument("--failure-rate", type=float, default=0.0, help="random uplink failure probability")
    p.add_argument("--ack-loss-rate", type=float, default=0.0,
                   help="probability that a delivered batch loses its confirmation (forces re-delivery)")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--out", default=None, help="write the JSON report to this file")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point; returns the process exit code."""
    args = build_parser().parse_args(argv)
    if args.status:
        if not args.db:
            print("--status needs --db", file=sys.stderr)
            return 2
        with RingBuffer(args.db) as buf:
            print(json.dumps(buf.stats(), indent=2))
        return 0

    from .simulate import SimulationConfig, run_simulation

    from ..data.ioto import IoTOConfigError

    cfg = SimulationConfig.from_cli(args)
    try:
        report = run_simulation(cfg)
    except (ConnectionError, ValueError, IoTOConfigError) as exc:   # setup problems, not crashes
        print(f"error: {exc}", file=sys.stderr)
        return 2
    text = json.dumps(report, indent=2, default=str)
    print(text)
    if args.out:
        from pathlib import Path

        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    return 0 if report["integrity"]["lost"] in (0, None) else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
