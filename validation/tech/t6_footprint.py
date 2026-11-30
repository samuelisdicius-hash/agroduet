# SPDX-License-Identifier: Apache-2.0
"""T6 - resource footprint: CPU time and peak memory of one risk card; edge-node cost; package sizes.

Measured on THIS machine (see ``machine`` in the result) - NOT on Raspberry-Pi-class hardware; no Pi
figures are claimed or extrapolated.

1. **Risk card** (cached data, ``AGRODUET_OFFLINE=1``): in 3 fresh child processes each: imports of
   ``agroduet.engine.fusion``; card 1 (``dlg-ww-01``, 2024-05-20: weather years read from the on-disk cache
   and parsed in-process); card 2 (next day, parsed data already in memory); 10 more cards (other dates).
   CPU time = ``time.process_time()`` delta (user + system of all threads of the process); memory =
   resident set size (Windows: working set; ``peak_wset`` = peak working set) from ``psutil``.
2. **Edge node** (the Tier-A code path): a child process imports ``agroduet.edge.node`` and ingests 3,456
   readings (12 channels x 288 records, plain-Python values, no simulator) into a fresh SQLite ring
   buffer with local rules, then syncs them to an in-memory receiver; CPU per event, RSS, buffer size, and
   which third-party packages the edge process actually loaded (with their installed size here).
3. **Sizes**: ``agroduet`` package, PWA app shell (precache list of ``pwa/sw.js``, raw and gzip-6), deployable
   PWA folder, runtime dependencies (installed size of each distribution in this venv), weather cache.

Output: ``validation/results/tech_t6_footprint.json``. Usage::

    .venv/Scripts/python.exe validation/tech/t6_footprint.py
"""
from __future__ import annotations

import gzip
import json
import os
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from importlib import metadata
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import PY, RESULTS_DIR, ROOT, machine_info, now_iso, percentiles, pkg_versions, rel, rounded, write_json  # noqa: E402

OUT = RESULTS_DIR / "tech_t6_footprint.json"


# ------------------------------------------------------------------------------------------ child helpers
def _mem() -> dict[str, int | None]:
    import psutil

    mi = psutil.Process().memory_info()
    peak = getattr(mi, "peak_wset", None)
    if peak is None:
        try:
            import resource

            peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024   # Linux: KiB
        except Exception:  # noqa: BLE001
            peak = None
    return {"rss": int(mi.rss), "peak": int(peak) if peak is not None else None}


def child_card() -> dict[str, Any]:
    out: dict[str, Any] = {"at_start": _mem()}
    c0, w0 = time.process_time(), time.perf_counter()
    from agroduet import config
    from agroduet.engine import fusion
    out["import"] = {"cpu_s": time.process_time() - c0, "wall_s": time.perf_counter() - w0, **_mem()}
    field = config.FIELDS["dlg-ww-01"]

    def build(day: date) -> dict[str, Any]:
        c, w = time.process_time(), time.perf_counter()
        card = fusion.build_risk_card(field, day, lang="en")
        res = {"cpu_s": time.process_time() - c, "wall_s": time.perf_counter() - w, **_mem(),
               "json_bytes": len(card.model_dump_json())}
        return res
    out["card_1_cold"] = build(date(2024, 5, 20))
    out["card_2_warm"] = build(date(2024, 5, 21))
    more = [build(date(2024, 4, 1) + timedelta(days=5 * k)) for k in range(10)]
    out["cards_3_12"] = {"cpu_s": [m["cpu_s"] for m in more], "wall_s": [m["wall_s"] for m in more],
                         "rss_end": more[-1]["rss"], "peak_end": more[-1]["peak"]}
    import threading
    out["threads_at_end"] = threading.active_count()
    out["heavy_modules_loaded"] = sorted(m for m in ("numpy", "pandas", "scipy", "xarray", "rasterio", "httpx",
                                                     "pydantic", "shapely", "pyproj", "odc", "pystac_client")
                                         if m in sys.modules)
    return out


def child_edge(tmp: str) -> dict[str, Any]:
    out: dict[str, Any] = {"at_start": _mem()}
    c0, w0 = time.process_time(), time.perf_counter()
    from agroduet.edge.buffer import RingBuffer
    from agroduet.edge.node import EdgeNode
    from agroduet.edge.transport import MemoryTransport
    out["import"] = {"cpu_s": time.process_time() - c0, "wall_s": time.perf_counter() - w0, **_mem(),
                     "modules": len(sys.modules)}
    import math

    channels = [("air_temperature", "degC"), ("relative_humidity", "%"), ("precipitation", "mm"),
                ("leaf_wetness", "1"), ("soil_moisture_10cm", "m3 m-3"), ("soil_moisture_30cm", "m3 m-3"),
                ("soil_moisture_50cm", "m3 m-3"), ("soil_temperature_10cm", "degC"), ("wind_speed", "m s-1"),
                ("solar_radiation", "W m-2"), ("air_pressure", "hPa")]
    db = Path(tmp) / "edge_footprint.sqlite"
    buf = RingBuffer(db)
    receiver = MemoryTransport()
    station = EdgeNode("t6-edge", buf, receiver, 51.812, 11.707, crop="winter_wheat")
    lwc = EdgeNode("t6-edge-lwc", buf, receiver, 51.812, 11.707, crop="winter_wheat")
    t0 = datetime(2024, 5, 20, tzinfo=timezone.utc)
    c1, w1 = time.process_time(), time.perf_counter()
    n = 0
    for i in range(288):
        ts = t0 + timedelta(minutes=15 * i)
        h = (i % 96) / 4.0
        vals = [12 + 6 * math.sin((h - 9) / 24 * 2 * math.pi), 75 - 15 * math.sin((h - 9) / 24 * 2 * math.pi),
                0.2 if i % 37 < 3 else 0.0, 1.0 if (h < 7 or h > 21) else 0.0, 0.25, 0.27, 0.29,
                11 + 3 * math.sin((h - 11) / 24 * 2 * math.pi), 2.5, max(0.0, 700 * math.sin((h - 5) / 16 * math.pi)), 1003.0]
        for (var, unit), v in zip(channels, vals):
            station.ingest(var, v, unit, ts)
            n += 1
        lwc.ingest("leaf_wetness", vals[3], "1", ts)
        n += 1
    ingest_cpu, ingest_wall = time.process_time() - c1, time.perf_counter() - w1
    out["ingest"] = {"events": n, "cpu_s": ingest_cpu, "wall_s": ingest_wall, "cpu_ms_per_event": 1000 * ingest_cpu / n,
                     "wall_ms_per_event": 1000 * ingest_wall / n, **_mem(),
                     "buffer_files_bytes": sum((Path(str(db) + s).stat().st_size if Path(str(db) + s).exists() else 0)
                                               for s in ("", "-wal", "-shm")),
                     "alerts": station.counters["alerts"] + lwc.counters["alerts"]}
    c2, w2 = time.process_time(), time.perf_counter()
    res = station.sync(max_batches=100)
    out["sync_to_memory_receiver"] = {"sent": res["sent"], "cpu_s": time.process_time() - c2,
                                      "wall_s": time.perf_counter() - w2, **_mem()}
    buf.close()
    out["modules_loaded_total"] = len(sys.modules)
    top = sorted({m.split(".")[0] for m in sys.modules if not m.startswith("_")})
    out["top_level_modules"] = top
    return out


# ------------------------------------------------------------------------------------------ parent
def run_child(kind: str, extra: list[str] | None = None) -> dict[str, Any]:
    env = dict(os.environ)
    env["AGRODUET_OFFLINE"] = "1"
    w = time.perf_counter()
    p = subprocess.run([PY, __file__, f"--child-{kind}", *(extra or [])], cwd=str(ROOT), env=env,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if p.returncode != 0:
        return {"error": p.stderr[-1500:]}
    data = json.loads(p.stdout.strip().splitlines()[-1])
    data["process_wall_s"] = time.perf_counter() - w
    return data


def dir_size(path: Path, exclude: tuple[str, ...] = ("__pycache__",)) -> dict[str, int]:
    files = [p for p in path.rglob("*") if p.is_file() and not any(x in p.parts for x in exclude)]
    return {"files": len(files), "bytes": sum(p.stat().st_size for p in files)}


def dist_size(name: str) -> int | None:
    try:
        d = metadata.distribution(name)
    except metadata.PackageNotFoundError:
        return None
    total = 0
    for f in d.files or []:
        try:
            total += Path(d.locate_file(f)).stat().st_size
        except OSError:
            pass
    return total


def runtime_requirements() -> list[str]:
    names = []
    for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("# Test"):
            break                       # everything below is test/validation tooling
        if not line or line.startswith("#"):
            continue
        name = line.split("#")[0].split("@")[0].split(">=")[0].split("==")[0].split("[")[0].strip()
        if "test-only" in line or "validation-only" in line:
            continue
        names.append(name)
    return names


def sizes(edge_modules: list[str]) -> dict[str, Any]:
    import t4_pwa

    py = [p for p in (ROOT / "agroduet").rglob("*.py") if "__pycache__" not in p.parts]
    lines = sum(len(p.read_text(encoding="utf-8").splitlines()) for p in py)
    i18n = [p for p in (ROOT / "agroduet" / "i18n").glob("*.json")]
    shell = t4_pwa.shell_on_disk()
    pwa_all = dir_size(ROOT / "pwa")
    pwa_deploy = dir_size(ROOT / "pwa", exclude=("__pycache__", "tests", "mock", "tools"))
    pkg_map = metadata.packages_distributions()
    runtime = {}
    for name in runtime_requirements():
        runtime[name] = dist_size(name)
    incidental = {"psutil": "imported by this measurement script, not by the edge code",
                  "click": "httpx imports its optional CLI module when click/rich/pygments are installed",
                  "rich": "httpx optional CLI (see click)", "Pygments": "httpx optional CLI (see click)"}
    edge_dists = sorted({d for m in edge_modules for d in pkg_map.get(m, [])} - set(incidental))
    edge_sizes = {d: dist_size(d) for d in edge_dists}
    site = Path(metadata.distribution("pip").locate_file("")).resolve()
    return {
        "agroduet_package": {"py_files": len(py), "py_bytes": sum(p.stat().st_size for p in py), "py_lines": lines,
                             "i18n_json_bytes": sum(p.stat().st_size for p in i18n)},
        "pwa_app_shell": {k: shell[k] for k in ("files", "raw_bytes_total", "gzip6_bytes_total", "own_code_raw_bytes",
                                                "own_code_gzip6_bytes", "leaflet_raw_bytes", "leaflet_gzip6_bytes")},
        "pwa_folder_all": pwa_all, "pwa_folder_deployable_without_tests_mock_tools": pwa_deploy,
        "runtime_dependencies_installed_bytes": runtime,
        "runtime_dependencies_total_bytes": sum(v for v in runtime.values() if v),
        "edge_process_third_party_distributions": edge_sizes,
        "edge_process_third_party_total_bytes": sum(v for v in edge_sizes.values() if v),
        "edge_process_incidental_imports_excluded": incidental,
        # measured, not asserted: before the fix of D6 the edge rule engine imported agroduet.disease.rules
        # (pandas); since then it reads the shared thresholds from agroduet.disease.thresholds (stdlib only)
        "edge_pandas_note": "edge child process loaded: " + (", ".join(m for m in ("pandas", "numpy")
                                                                     if m in edge_modules) or "neither pandas nor numpy"),
        "site_packages_total": dir_size(site, exclude=("__pycache__",)),
        "weather_cache": {d.name: dir_size(d) for d in sorted((ROOT / ".cache" / "open-meteo" / "archive").glob("*"))},
        "test_fixtures": dir_size(ROOT / "tests" / "fixtures"),
        "note": "installed sizes are this venv's Windows x86-64 wheels (Python 3.14); other platforms (e.g. ARM) differ",
    }


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "--child-card":
        print(json.dumps(child_card()))
        return 0
    if argv and argv[0] == "--child-edge":
        print(json.dumps(child_edge(argv[1])))
        return 0
    import tempfile

    res: dict[str, Any] = {"task": "T6 resource footprint", "generated_at": now_iso(), "machine": machine_info(),
                           "versions": pkg_versions(["numpy", "pandas", "scipy", "pydantic", "psutil"])}
    cards = [run_child("card") for _ in range(3)]
    res["risk_card_runs"] = cards
    ok = [c for c in cards if "error" not in c]

    def stat(path: list[str]) -> dict[str, Any]:
        vals = []
        for c in ok:
            v: Any = c
            for k in path:
                v = v[k]
            vals.extend(v if isinstance(v, list) else [v])
        return percentiles(vals, (50,))
    mib = 1024 * 1024
    res["risk_card_summary"] = {
        "processes": len(ok), "errors": len(cards) - len(ok),
        "import_cpu_s": stat(["import", "cpu_s"]), "import_wall_s": stat(["import", "wall_s"]),
        "rss_after_import_mib": percentiles([c["import"]["rss"] / mib for c in ok], (50,)),
        "card_1_cold_cpu_s": stat(["card_1_cold", "cpu_s"]), "card_1_cold_wall_s": stat(["card_1_cold", "wall_s"]),
        "card_2_warm_cpu_s": stat(["card_2_warm", "cpu_s"]), "card_2_warm_wall_s": stat(["card_2_warm", "wall_s"]),
        "cards_3_12_cpu_s": stat(["cards_3_12", "cpu_s"]), "cards_3_12_wall_s": stat(["cards_3_12", "wall_s"]),
        "rss_after_card_1_mib": percentiles([c["card_1_cold"]["rss"] / mib for c in ok], (50,)),
        "peak_rss_after_card_1_mib": percentiles([c["card_1_cold"]["peak"] / mib for c in ok if c["card_1_cold"]["peak"]], (50,)),
        "peak_rss_end_of_process_mib": percentiles([c["cards_3_12"]["peak_end"] / mib for c in ok if c["cards_3_12"]["peak_end"]], (50,)),
        "card_json_bytes": ok[0]["card_1_cold"]["json_bytes"] if ok else None,
        "heavy_modules_loaded": ok[0]["heavy_modules_loaded"] if ok else None,
        "definitions": "cpu = process_time delta (user+system, all threads); peak = Windows peak working set "
                       "(process lifetime maximum, includes interpreter and imports)",
    }
    with tempfile.TemporaryDirectory(prefix="agroduet-t6-") as tmp:
        edge = [run_child("edge", [str(Path(tmp) / f"run{i}")]) for i in range(3)]   # RingBuffer creates the dir
    res["edge_runs"] = edge
    eok = [e for e in edge if "error" not in e]
    res["edge_summary"] = {
        "processes": len(eok), "errors": len(edge) - len(eok),
        "rss_after_import_mib": percentiles([e["import"]["rss"] / mib for e in eok], (50,)),
        "import_cpu_s": percentiles([e["import"]["cpu_s"] for e in eok], (50,)),
        "ingest_cpu_ms_per_event": percentiles([e["ingest"]["cpu_ms_per_event"] for e in eok], (50,)),
        "ingest_wall_ms_per_event": percentiles([e["ingest"]["wall_ms_per_event"] for e in eok], (50,)),
        "rss_after_3456_events_mib": percentiles([e["ingest"]["rss"] / mib for e in eok], (50,)),
        "peak_rss_mib": percentiles([e["sync_to_memory_receiver"]["peak"] / mib for e in eok if e["sync_to_memory_receiver"]["peak"]], (50,)),
        "buffer_bytes_3456_events": percentiles([e["ingest"]["buffer_files_bytes"] for e in eok], (50,)),
        "sync_3456_cpu_s": percentiles([e["sync_to_memory_receiver"]["cpu_s"] for e in eok], (50,)),
        "third_party_top_level_modules": sorted(set(eok[0]["top_level_modules"]) & {
            "numpy", "pandas", "scipy", "pydantic", "pydantic_core", "httpx", "httpcore", "paho", "requests", "shapely",
            "xarray", "rasterio", "anyio", "certifi", "idna", "h11", "sniffio", "dateutil", "pytz", "tzdata"}) if eok else None,
    }
    res["sizes"] = sizes(eok[0]["top_level_modules"] if eok else [])
    write_json(OUT, rounded(res, 4))
    print(json.dumps(rounded(res["risk_card_summary"], 3), indent=1))
    print(json.dumps(rounded(res["edge_summary"], 3), indent=1))
    print(json.dumps({k: v for k, v in res["sizes"].items() if k not in ("runtime_dependencies_installed_bytes", "weather_cache")},
                     indent=1)[:3000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
