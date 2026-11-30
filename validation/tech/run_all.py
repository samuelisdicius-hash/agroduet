# SPDX-License-Identifier: Apache-2.0
"""Run the whole technical lab validation (T2-T6, then T1) one after another and compile the summary.

The performance scripts run strictly one at a time (they share this machine's CPUs); T1 runs last because it
takes longest and does not influence the others. Each script writes its own ``validation/results/tech_*``
files; ``summarize.py`` then compiles ``tech_summary.json``. Network access is needed for T5 (live STAC), the
network-marked tests of T1, and live risk cards in T4 (Open-Meteo forecast).

Usage (from ``prototype/``): ``.venv/Scripts/python.exe validation/tech/run_all.py [--skip t1 ...]``
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
STEPS = [("t2", "t2_edge_resilience.py"), ("t3", "t3_api_performance.py"), ("t4", "t4_pwa.py"),
         ("t5", "t5_interop.py"), ("t6", "t6_footprint.py"), ("t1", "t1_test_suite.py"), ("summary", "summarize.py")]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--skip", nargs="*", default=[], choices=[s for s, _ in STEPS])
    args = ap.parse_args(argv)
    status = {}
    for key, script in STEPS:
        if key in args.skip:
            continue
        t0 = time.perf_counter()
        rc = subprocess.run([sys.executable, str(HERE / script)], cwd=str(ROOT)).returncode
        status[key] = (rc, round(time.perf_counter() - t0, 1))
        print(f"== {key}: exit {rc} after {status[key][1]} s", flush=True)
    return 0 if all(rc == 0 for rc, _ in status.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
