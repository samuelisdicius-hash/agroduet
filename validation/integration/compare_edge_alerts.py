# SPDX-License-Identifier: Apache-2.0
"""Compare the alerts an edge node raised locally with the alerts the cloud API recomputed.

Input: the JSON written by ``python -m agroduet.edge.node --simulate ... --api <URL> --out <file>``
(local alert ids and the event counts of the run) and a running AgroDuet API (``GET /api/v1/edge/alerts``).
The cloud recomputes alerts from the uploaded events with the same deterministic rule engine
(:mod:`agroduet.edge.rules`); both sets must be identical.

Run from ``prototype/``::

    .venv/Scripts/python.exe validation/integration/compare_edge_alerts.py --api http://127.0.0.1:8000 \
        --sim validation/results/edge_outage_72h_api.json --out validation/results/edge_cloud_vs_local_alerts.json
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import httpx


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="edge (local) vs cloud (recomputed) alert ids")
    parser.add_argument("--api", default="http://127.0.0.1:8000")
    parser.add_argument("--sim", required=True, help="JSON output of the edge simulator run")
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    sim = json.loads(Path(args.sim).read_text(encoding="utf-8"))
    local_ids = set(sim["alerts"]["ids"])
    devices = list(sim["data"]["devices"])
    cloud: list[dict] = []
    with httpx.Client(base_url=args.api, timeout=30.0) as client:
        for dev in devices:
            r = client.get("/api/v1/edge/alerts", params={"device_id": dev, "limit": 5000})
            r.raise_for_status()
            cloud += r.json()
    cloud_ids = {a["alert_id"] for a in cloud}
    result = {
        "checked_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "api": args.api, "simulation_file": args.sim, "devices": devices,
        "events": {"generated": sim["integrity"]["generated"], "received_unique": sim["integrity"]["received_unique"],
                   "lost": sim["integrity"]["lost"], "server_accepted": sim.get("server_counts", {}).get("accepted"),
                   "server_duplicates": sim.get("server_counts", {}).get("duplicates")},
        "local_alerts": len(local_ids), "cloud_alerts": len(cloud_ids),
        "identical": cloud_ids == local_ids,
        "only_local": sorted(local_ids - cloud_ids), "only_cloud": sorted(cloud_ids - local_ids),
        "cloud_by_kind": dict(Counter(f"{a['kind']}:{a['target']}:{a['level']}" for a in cloud)),
        "cloud_triggered_locally_flags": dict(Counter(str(a["triggered_locally"]) for a in cloud)),
    }
    Path(args.out).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: result[k] for k in ("events", "local_alerts", "cloud_alerts", "identical")}))
    return 0 if result["identical"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
