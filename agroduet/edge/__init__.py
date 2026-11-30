# SPDX-License-Identifier: Apache-2.0
"""AgroDuet edge tier (Tier A): persistent ring buffer, local alert rules, uplink transports.

Typical use on a Raspberry-Pi-class gateway::

    from agroduet.edge import EdgeNode, HttpTransport, RingBuffer

    buf = RingBuffer("/var/lib/agroduet/edge.sqlite", capacity=100_000)
    node = EdgeNode("dlg-edge-01", buf, HttpTransport("http://cloud:8000"), lat=51.812, lon=11.707)
    alerts = node.ingest("air_temperature", -1.2, "degC", ts)   # local rules, no cloud needed
    node.sync()                                                 # forwards when the uplink works

Names are imported lazily (PEP 562) so that ``python -m agroduet.edge.node`` does not import the
module twice.
"""
from __future__ import annotations

import importlib
from typing import Any

_EXPORTS = {
    "RingBuffer": ".buffer",
    "EdgeNode": ".node",
    "RuleEngine": ".rules", "evaluate_events": ".rules", "normalize_reading": ".rules",
    "Transport": ".transport", "TransportError": ".transport", "TransportUnavailable": ".transport",
    "TransportRejected": ".transport", "HttpTransport": ".transport", "MqttTransport": ".transport",
    "IoTOTransport": ".transport", "MemoryTransport": ".transport", "FlakyTransport": ".transport",
}
__all__ = sorted(_EXPORTS)


def __getattr__(name: str) -> Any:
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(importlib.import_module(module, __name__), name)
