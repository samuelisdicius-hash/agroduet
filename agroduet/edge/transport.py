# SPDX-License-Identifier: Apache-2.0
"""Uplink transports for the AgroDuet edge node (Tier A -> Tier B / NOSTRADAMUS IoTO).

Every transport implements one method, ``send(events) -> list[str]``, which returns the
``event_id`` values the receiver has *confirmed*. The edge node deletes events from its
:class:`~agroduet.edge.buffer.RingBuffer` only for those ids, which gives at-least-once delivery:
an event is never removed before a confirmation, but it may be delivered twice when a confirmation
is lost. Receivers therefore de-duplicate on ``event_id`` (the AgroDuet API endpoint
``POST /api/v1/edge/events`` is idempotent by contract).

Failures are signalled with exceptions so that the node can back off:

* :class:`TransportUnavailable` - no connectivity, timeout, HTTP 408/429/5xx, broker down, no PUBACK.
* :class:`TransportRejected` - the receiver refused the batch (HTTP 4xx, bad credentials, schema
  mismatch). The node keeps the events (nothing is ever discarded automatically) and surfaces the
  error, because a configuration problem must not silently delete field data.
* :class:`TransportError` - anything else (e.g. inconsistent acknowledgement counts).

Implementations: :class:`HttpTransport` (AgroDuet REST API), :class:`MqttTransport` (paho-mqtt v2,
QoS 1, IoTO Edge Gateway / any MQTT broker), :class:`IoTOTransport` (NOSTRADAMUS IoT Observatory via
the official SDK, see :mod:`agroduet.data.ioto`), plus two test doubles: :class:`MemoryTransport`
(an idempotent in-memory receiver) and :class:`FlakyTransport` (scheduled outages, random failures
and lost acknowledgements).
"""
from __future__ import annotations

import gzip as _gzip
import logging
import os
import random
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

import httpx
from pydantic import TypeAdapter

from .. import config
from ..models import EdgeEvent

if TYPE_CHECKING:  # pragma: no cover
    from ..data.ioto import IoTOAdapter

__all__ = [
    "Transport", "TransportError", "TransportUnavailable", "TransportRejected",
    "encode_events", "decode_events",
    "HttpTransport", "MqttTransport", "IoTOTransport", "MemoryTransport", "FlakyTransport",
    "is_loopback_host", "insecure_credentials_allowed", "refuse_cleartext_credentials",
]

log = logging.getLogger(__name__)

_EVENTS_ADAPTER: TypeAdapter[list[EdgeEvent]] = TypeAdapter(list[EdgeEvent])


class TransportError(RuntimeError):
    """A batch was not confirmed; it stays in the buffer and is retried later."""


class TransportUnavailable(TransportError):
    """The uplink is unreachable or overloaded (transient); retry with backoff."""


class TransportRejected(TransportError):
    """The receiver refused the batch (non-transient); events are kept, the error is surfaced."""


@runtime_checkable
class Transport(Protocol):
    """Uplink interface used by :class:`~agroduet.edge.node.EdgeNode`."""

    def send(self, events: list[EdgeEvent]) -> list[str]:
        """Deliver ``events``; return the ``event_id`` values the receiver confirmed."""
        ...


def encode_events(events: Sequence[EdgeEvent], *, gzip: bool = False, level: int = 6) -> bytes:
    """Compact JSON array of events (the ``POST /api/v1/edge/events`` body), optionally gzipped."""
    raw = _EVENTS_ADAPTER.dump_json(list(events))
    return _gzip.compress(raw, compresslevel=level, mtime=0) if gzip else raw


def decode_events(payload: bytes) -> list[EdgeEvent]:
    """Inverse of :func:`encode_events` (detects gzip by its magic bytes)."""
    if payload[:2] == b"\x1f\x8b":
        payload = _gzip.decompress(payload)
    return _EVENTS_ADAPTER.validate_json(payload)


def _ids(events: Sequence[EdgeEvent]) -> list[str]:
    return [ev.event_id for ev in events]


# ================================================================================ credentials
def is_loopback_host(host: str | None) -> bool:
    """True for ``localhost`` and loopback addresses (127.0.0.0/8, ::1)."""
    import ipaddress

    h = (host or "").strip().strip("[]").lower()
    if h in ("localhost", "localhost.localdomain"):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def insecure_credentials_allowed() -> bool:
    """``AGRODUET_ALLOW_INSECURE_CREDENTIALS=1`` explicitly allows credentials over cleartext links."""
    return os.getenv("AGRODUET_ALLOW_INSECURE_CREDENTIALS", "0").strip().lower() in ("1", "true", "yes")


def refuse_cleartext_credentials(what: str, host: str | None, encrypted: bool,
                                 allow_insecure: bool | None = None) -> None:
    """Raise ``ValueError`` before credentials would travel unencrypted to a non-loopback host.

    Fix 2026-11-30 (security review): the CLI could only send MQTT passwords and the API bearer token in
    cleartext. Loopback hosts (lab set-up) are exempt; ``allow_insecure`` / the environment variable
    :func:`insecure_credentials_allowed` is the explicit override.
    """
    if encrypted or is_loopback_host(host):
        return
    if allow_insecure if allow_insecure is not None else insecure_credentials_allowed():
        return
    raise ValueError(f"refusing to send {what} unencrypted to {host}: use TLS (https:// for the API, "
                     "--mqtt-tls / AGRODUET_MQTT_TLS=1 for MQTT) or set AGRODUET_ALLOW_INSECURE_CREDENTIALS=1")


# ======================================================================================= HTTP
class HttpTransport:
    """POST batches to the AgroDuet API (``/api/v1/edge/events``).

    The endpoint answers ``{"accepted": n, "duplicates": m}`` and is idempotent on ``event_id``;
    the whole batch is confirmed when ``accepted + duplicates == len(batch)``.

    Args:
        base_url: API origin, e.g. ``http://127.0.0.1:8000`` (env ``AGRODUET_API_URL``).
        path: endpoint path.
        gzip: send the body gzip-compressed with ``Content-Encoding: gzip``. The server must
            decompress request bodies (Starlette does not do this by itself), so it is off by default.
        timeout: request timeout in seconds.
        token: optional bearer token (env ``AGRODUET_EDGE_TOKEN``); never hard-coded. It is only sent
            over ``https://`` or to a loopback host (see :func:`refuse_cleartext_credentials`).
        client: inject an ``httpx.Client`` (tests use ``httpx.MockTransport``).
        allow_insecure: allow the token over plain ``http://`` to another host (default: env
            ``AGRODUET_ALLOW_INSECURE_CREDENTIALS``).

    Raises:
        ValueError: a token would be sent unencrypted to a non-loopback host.
    """

    def __init__(self, base_url: str | None = None, *, path: str = "/api/v1/edge/events",
                 gzip: bool = False, timeout: float = 10.0, token: str | None = None,
                 client: httpx.Client | None = None, allow_insecure: bool | None = None) -> None:
        base = base_url or os.getenv("AGRODUET_API_URL", "http://127.0.0.1:8000")
        self.url = base.rstrip("/") + path
        self.gzip = gzip
        self._token = token if token is not None else os.getenv("AGRODUET_EDGE_TOKEN") or None
        if self._token:
            parsed = httpx.URL(self.url)
            refuse_cleartext_credentials("the API bearer token", parsed.host, parsed.scheme == "https",
                                         allow_insecure)
        self._client = client or httpx.Client(timeout=timeout)
        self._owns_client = client is None
        self.stats: dict[str, int] = {"requests": 0, "events": 0, "body_bytes": 0, "raw_json_bytes": 0,
                                      "accepted": 0, "duplicates": 0}
        self.last_response: dict[str, Any] | None = None

    def send(self, events: list[EdgeEvent]) -> list[str]:
        if not events:
            return []
        raw = encode_events(events)
        body = _gzip.compress(raw, compresslevel=6, mtime=0) if self.gzip else raw
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.gzip:
            headers["Content-Encoding"] = "gzip"
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        try:
            resp = self._client.post(self.url, content=body, headers=headers)
        except httpx.TimeoutException as exc:
            raise TransportUnavailable(f"timeout posting to {self.url}: {exc}") from exc
        except httpx.TransportError as exc:  # connect errors, DNS, resets, ...
            raise TransportUnavailable(f"cannot reach {self.url}: {exc}") from exc
        self.stats["requests"] += 1
        if resp.status_code in (408, 425, 429) or resp.status_code >= 500:
            raise TransportUnavailable(f"HTTP {resp.status_code} from {self.url}")
        if resp.status_code >= 400:
            raise TransportRejected(f"HTTP {resp.status_code} from {self.url}: {resp.text[:300]}")
        try:
            data = resp.json()
            accepted, duplicates = int(data["accepted"]), int(data["duplicates"])
        except (ValueError, KeyError, TypeError) as exc:
            raise TransportError(f"unexpected response from {self.url}: {resp.text[:300]}") from exc
        if accepted + duplicates != len(events):
            raise TransportError(f"server confirmed {accepted}+{duplicates} of {len(events)} events")
        self.last_response = data
        self.stats["events"] += len(events)
        self.stats["body_bytes"] += len(body)
        self.stats["raw_json_bytes"] += len(raw)
        self.stats["accepted"] += accepted
        self.stats["duplicates"] += duplicates
        return _ids(events)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()


# ======================================================================================= MQTT
class MqttTransport:
    """Publish batches over MQTT (paho-mqtt >= 2.0 callback API v2), QoS 1.

    One MQTT message carries one batch (JSON array of events, same body as the HTTP endpoint) on
    topic ``agroduet/{device_id}/events``; events of several devices (gateway setup) are split by
    device. Event ids are confirmed **only after the broker's PUBACK** for that message
    (``MQTTMessageInfo.is_published()`` turns true when the PUBACK arrives for QoS > 0); for MQTT v5
    a PUBACK reason code >= 0x80 counts as a rejection. Messages that time out without PUBACK are not
    confirmed, so they are re-sent later (at-least-once: the broker may then see duplicates).

    Args:
        host, port: broker address (defaults: ``config.MQTT_HOST`` / ``config.MQTT_PORT``).
        qos: 1 (default) or 2; QoS 0 is refused because it cannot give at-least-once delivery.
        connect_timeout: seconds to wait for CONNACK.
        publish_timeout: seconds to wait for all PUBACKs of one ``send`` call.
        username, password: optional credentials (env ``AGRODUET_MQTT_USERNAME`` /
            ``AGRODUET_MQTT_PASSWORD``). They are only sent with TLS or to a loopback broker
            (see :func:`refuse_cleartext_credentials`; override ``allow_insecure``).
        tls: enable TLS (default: env ``AGRODUET_MQTT_TLS=1``); ``ca_certs`` (env ``AGRODUET_MQTT_CA``)
            is a CA bundle for a private broker CA, otherwise the system CA store is used.
        gzip: gzip the message payload (subscribers must then decompress).
        client_factory: returns a paho-compatible client (tests inject a fake).
    """

    def __init__(self, host: str | None = None, port: int | None = None, *,
                 topic_template: str = "agroduet/{device_id}/events", qos: int = 1,
                 client_id: str | None = None, keepalive: int = 60, connect_timeout: float = 5.0,
                 publish_timeout: float = 10.0, max_events_per_message: int = 500,
                 username: str | None = None, password: str | None = None, tls: bool | None = None,
                 gzip: bool = False, protocol: str = "3.1.1",
                 client_factory: Callable[[], Any] | None = None, ca_certs: str | None = None,
                 allow_insecure: bool | None = None) -> None:
        if qos not in (1, 2):
            raise ValueError("MqttTransport requires QoS 1 or 2 (QoS 0 gives no delivery confirmation)")
        self.host = host or config.MQTT_HOST
        self.port = int(port or config.MQTT_PORT)
        self.topic_template = topic_template
        self.qos = qos
        self.keepalive = keepalive
        self.connect_timeout = connect_timeout
        self.publish_timeout = publish_timeout
        self.max_events_per_message = max_events_per_message
        self.gzip = gzip
        self.protocol = protocol
        self.client_id = client_id or f"agroduet-edge-{uuid.uuid4().hex[:12]}"
        self._username = username if username is not None else os.getenv("AGRODUET_MQTT_USERNAME")
        self._password = password if password is not None else os.getenv("AGRODUET_MQTT_PASSWORD")
        if tls is None:
            tls = os.getenv("AGRODUET_MQTT_TLS", "0").strip().lower() in ("1", "true", "yes")
        self._tls = bool(tls)
        self._ca_certs = ca_certs if ca_certs is not None else (os.getenv("AGRODUET_MQTT_CA") or None)
        if self._username or self._password:
            refuse_cleartext_credentials("MQTT credentials", self.host, self._tls, allow_insecure)
        self._factory = client_factory or self._paho_client
        self._client: Any = None
        self._loop_started = False
        self._connack = threading.Event()
        self._connack_rc: Any = None
        self._puback_failed: set[int] = set()
        self._lock = threading.Lock()
        self.stats: dict[str, int] = {"messages": 0, "events": 0, "payload_bytes": 0, "timeouts": 0}

    # -- paho wiring
    def _paho_client(self) -> Any:
        import paho.mqtt.client as mqtt

        proto = mqtt.MQTTv5 if self.protocol == "5" else mqtt.MQTTv311
        kwargs: dict[str, Any] = {"callback_api_version": mqtt.CallbackAPIVersion.VERSION2,
                                  "client_id": self.client_id, "protocol": proto}
        if proto != mqtt.MQTTv5:
            kwargs["clean_session"] = True
        client = mqtt.Client(**kwargs)
        client.max_queued_messages_set(1000)
        client.reconnect_delay_set(min_delay=1, max_delay=60)
        return client

    def _on_connect(self, client: Any, userdata: Any, flags: Any, reason_code: Any,
                    properties: Any = None) -> None:
        self._connack_rc = reason_code
        self._connack.set()

    def _on_disconnect(self, client: Any, userdata: Any, flags: Any = None, reason_code: Any = None,
                       properties: Any = None) -> None:
        self._connack.clear()

    def _on_publish(self, client: Any, userdata: Any, mid: int, reason_code: Any = None,
                    properties: Any = None) -> None:
        # Called by paho *before* the MQTTMessageInfo is flagged as published.
        if reason_code is not None and getattr(reason_code, "is_failure", False):
            with self._lock:
                self._puback_failed.add(mid)

    def connect(self) -> None:
        """Connect (blocking up to ``connect_timeout``); raises :class:`TransportUnavailable`.

        After the first successful connection paho's network thread reconnects by itself
        (``reconnect_delay_set``); while it is disconnected ``send`` waits at most
        ``connect_timeout`` for that reconnect and then raises :class:`TransportUnavailable` instead
        of queueing messages inside paho (the events stay in the ring buffer).
        """
        if self._client is not None and self._client.is_connected():
            return
        if self._client is not None and self._loop_started:
            if self._connack.wait(self.connect_timeout) and self._client.is_connected():
                return
            raise TransportUnavailable(f"MQTT broker {self.host}:{self.port} disconnected")
        if self._client is None:
            client = self._factory()
            client.on_connect = self._on_connect
            client.on_disconnect = self._on_disconnect
            client.on_publish = self._on_publish
            if self._username:
                client.username_pw_set(self._username, self._password)
            if self._tls:
                client.tls_set(ca_certs=self._ca_certs) if self._ca_certs else client.tls_set()
            self._client = client
        self._connack.clear()
        try:
            self._client.connect(self.host, self.port, keepalive=self.keepalive)
        except (OSError, ValueError) as exc:
            raise TransportUnavailable(f"MQTT broker {self.host}:{self.port} unreachable: {exc}") from exc
        self._client.loop_start()
        self._loop_started = True
        if not self._connack.wait(self.connect_timeout):
            raise TransportUnavailable(f"no CONNACK from {self.host}:{self.port}")
        rc = self._connack_rc
        if rc is not None and getattr(rc, "is_failure", False):
            raise TransportRejected(f"MQTT connection refused: {rc}")

    def send(self, events: list[EdgeEvent]) -> list[str]:
        if not events:
            return []
        if self._client is None or not self._client.is_connected():
            self.connect()
        groups: OrderedDict[str, list[EdgeEvent]] = OrderedDict()
        for ev in events:
            groups.setdefault(ev.device_id, []).append(ev)
        pending: list[tuple[Any, list[EdgeEvent]]] = []
        stop = False
        for device_id, evs in groups.items():
            topic = self.topic_template.format(device_id=device_id)
            for i in range(0, len(evs), self.max_events_per_message):
                chunk = evs[i:i + self.max_events_per_message]
                payload = encode_events(chunk, gzip=self.gzip)
                info = self._client.publish(topic, payload, qos=self.qos)
                if info.rc != 0:  # MQTT_ERR_SUCCESS == 0 (e.g. MQTT_ERR_NO_CONN, queue full)
                    log.warning("MQTT publish not queued (rc=%s)", info.rc)
                    stop = True
                    break
                self.stats["messages"] += 1
                self.stats["payload_bytes"] += len(payload)
                pending.append((info, chunk))
            if stop:
                break
        confirmed: list[str] = []
        deadline = time.monotonic() + self.publish_timeout
        for info, chunk in pending:
            try:
                info.wait_for_publish(timeout=max(0.0, deadline - time.monotonic()))
                published = info.is_published()
            except (RuntimeError, ValueError):
                published = False
            with self._lock:
                rejected = info.mid in self._puback_failed
                self._puback_failed.discard(info.mid)
            if published and not rejected:
                confirmed.extend(_ids(chunk))
            elif not published:
                self.stats["timeouts"] += 1
        self.stats["events"] += len(confirmed)
        if not confirmed:
            raise TransportUnavailable("no PUBACK received for any message of the batch")
        return confirmed

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.disconnect()
                if self._loop_started:
                    self._client.loop_stop()
            finally:
                self._client = None
                self._loop_started = False


# ======================================================================================= IoTO
class IoTOTransport:
    """Send batches to a NOSTRADAMUS IoT Observatory collection via :class:`IoTOAdapter`.

    SDK exceptions are mapped onto transport errors: connection errors, timeouts, rate limits and
    retryable 5xx -> :class:`TransportUnavailable`; authentication, validation (400/422) and 404
    -> :class:`TransportRejected`. If a multi-chunk push fails part-way, the ids of the chunks that
    the server accepted are still confirmed.
    """

    def __init__(self, adapter: "IoTOAdapter | None" = None, collection_id: str | None = None) -> None:
        if adapter is None:
            from ..data.ioto import IoTOAdapter

            adapter = IoTOAdapter()
        self.adapter = adapter
        self.collection_id = collection_id or os.getenv("NOSTRADAMUS_IOTO_COLLECTION_ID", "")
        if not self.collection_id:
            raise ValueError("IoTOTransport needs a collection id (arg or NOSTRADAMUS_IOTO_COLLECTION_ID)")

    def send(self, events: list[EdgeEvent]) -> list[str]:
        if not events:
            return []
        from ..data.ioto import IoTOPushError

        try:
            sent = self.adapter.push_events(self.collection_id, events)
        except IoTOPushError as exc:
            if exc.sent > 0:
                return _ids(events[:exc.sent])
            raise _map_ioto_error(exc.cause) from exc
        except Exception as exc:  # SDK errors
            raise _map_ioto_error(exc) from exc
        return _ids(events[:sent])

    def close(self) -> None:
        self.adapter.close()


def _map_ioto_error(exc: BaseException) -> TransportError:
    from nostradamus_ioto_sdk import exceptions as sdk

    from ..data.ioto import IoTOConfigError

    if isinstance(exc, IoTOConfigError):
        return TransportRejected(f"IoTO not configured: {exc}")
    if isinstance(exc, (sdk.APIConnectionError, sdk.RequestTimeoutError, sdk.RateLimitError)):
        return TransportUnavailable(f"IoTO unavailable: {exc}")
    if isinstance(exc, (sdk.AuthenticationError, sdk.ValidationError, sdk.ResourceNotFoundError)):
        return TransportRejected(f"IoTO rejected the batch: {exc}")
    if isinstance(exc, sdk.APIError):
        code = exc.status_code or 0
        if code in (408, 429) or code >= 500:
            return TransportUnavailable(f"IoTO HTTP {code}: {exc}")
        if code:
            return TransportRejected(f"IoTO HTTP {code}: {exc}")
        return TransportUnavailable(f"IoTO error: {exc}")
    if isinstance(exc, httpx.TransportError):
        return TransportUnavailable(f"IoTO unreachable: {exc}")
    return TransportError(f"IoTO push failed: {exc!r}")


# ================================================================================ test doubles
class MemoryTransport:
    """Idempotent in-memory receiver (stands in for the cloud endpoint in tests/simulations).

    Stores each ``event_id`` once; re-deliveries are counted in :attr:`duplicates` but not stored,
    mirroring the contract of ``POST /api/v1/edge/events``. With ``forward_to`` it becomes a
    recording pass-through: the batch is first sent through the real transport and only the events
    *confirmed* by it are recorded (used by the simulator to audit any uplink).
    """

    def __init__(self, forward_to: Transport | None = None) -> None:
        self.forward_to = forward_to
        self.events: dict[str, EdgeEvent] = {}
        self.deliveries = 0      # confirmed events, including re-deliveries
        self.duplicates = 0      # re-delivered events (already stored)
        self.batches = 0

    def send(self, events: list[EdgeEvent]) -> list[str]:
        if self.forward_to is not None:
            confirmed = set(self.forward_to.send(events))
            events = [ev for ev in events if ev.event_id in confirmed]
        self.batches += 1
        for ev in events:
            self.deliveries += 1
            if ev.event_id in self.events:
                self.duplicates += 1
            else:
                self.events[ev.event_id] = ev
        return _ids(events)

    def close(self) -> None:
        close = getattr(self.forward_to, "close", None)
        if callable(close):
            close()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class FlakyTransport:
    """Wraps another transport and injects failures (test double).

    Args:
        inner: the real (or in-memory) transport.
        outages: ``[(start, end), ...]`` UTC windows during which every send fails with
            :class:`TransportUnavailable` (judged by ``clock()``, so simulated time works).
        failure_rate: probability that a send fails *before* reaching ``inner``.
        ack_loss_rate: probability that ``inner`` received the batch but the confirmation is lost
            (raises after delivery) - this produces genuine re-deliveries/duplicates.
        seed: RNG seed for reproducible runs.
        clock: returns the current UTC time (default: wall clock).
    """

    def __init__(self, inner: Transport, *, outages: Sequence[tuple[datetime, datetime]] = (),
                 failure_rate: float = 0.0, ack_loss_rate: float = 0.0, seed: int | None = 0,
                 clock: Callable[[], datetime] | None = None) -> None:
        for p in (failure_rate, ack_loss_rate):
            if not 0.0 <= p <= 1.0:
                raise ValueError("rates must be within [0, 1]")
        self.inner = inner
        self.outages = [(_aware(a), _aware(b)) for a, b in outages]
        self.failure_rate = failure_rate
        self.ack_loss_rate = ack_loss_rate
        self._rng = random.Random(seed)
        self._clock = clock or _utcnow
        self.counts: dict[str, int] = {"attempts": 0, "outage": 0, "random_failure": 0,
                                       "ack_lost": 0, "delivered_batches": 0}

    def offline_at(self, when: datetime) -> bool:
        """True if ``when`` falls inside a scheduled outage."""
        when = _aware(when)
        return any(start <= when < end for start, end in self.outages)

    def send(self, events: list[EdgeEvent]) -> list[str]:
        self.counts["attempts"] += 1
        if self.offline_at(self._clock()):
            self.counts["outage"] += 1
            raise TransportUnavailable("scheduled outage (FlakyTransport)")
        if self.failure_rate and self._rng.random() < self.failure_rate:
            self.counts["random_failure"] += 1
            raise TransportUnavailable("random failure (FlakyTransport)")
        confirmed = self.inner.send(events)
        self.counts["delivered_batches"] += 1
        if self.ack_loss_rate and self._rng.random() < self.ack_loss_rate:
            self.counts["ack_lost"] += 1
            raise TransportUnavailable("confirmation lost after delivery (FlakyTransport)")
        return confirmed

    def close(self) -> None:
        close = getattr(self.inner, "close", None)
        if callable(close):
            close()


def _aware(ts: datetime) -> datetime:
    return ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts.astimezone(timezone.utc)


def describe_transport(transport: object) -> str:
    """Short human-readable label used in CLI summaries."""
    if isinstance(transport, FlakyTransport):
        return f"flaky({describe_transport(transport.inner)})"
    if isinstance(transport, HttpTransport):
        return f"http({transport.url}{', gzip' if transport.gzip else ''})"
    if isinstance(transport, MqttTransport):
        return f"mqtt({transport.host}:{transport.port}, qos={transport.qos})"
    if isinstance(transport, IoTOTransport):
        return f"ioto(collection={transport.collection_id})"
    return type(transport).__name__
