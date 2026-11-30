# SPDX-License-Identifier: Apache-2.0
"""Build the DWD phenology fixture used to calibrate / validate ``agroduet.disease.phenology``.

Usage (from ``prototype/``)::

    .venv/Scripts/python.exe tests/fixtures/disease_make_dwd_fixture.py

Source: Deutscher Wetterdienst (DWD), Climate Data Center, phenological observations of the
"annual reporters" network, crops (Winterweizen = winter wheat, object 202; Wintergerste = winter
barley, object 204). Licence: CC BY 4.0 (https://opendata.dwd.de/climate_environment/CDC/Terms_of_use.pdf).
Files used (https://opendata.dwd.de/climate_environment/CDC/observations_germany/phenology/
annual_reporters/crops/): ``historical/PH_Jahresmelder_Landwirtschaft_Kulturpflanze_<crop>_<from>_2024_hist.txt``
and ``recent/PH_Jahresmelder_Landwirtschaft_Kulturpflanze_<crop>_akt.txt``; station list
``https://opendata.dwd.de/climate_environment/CDC/help/PH_Beschreibung_Phaenologie_Stationen_Jahresmelder.txt``.

The historical files are large (~120-140 MB each); they are *streamed* and filtered on the fly
(nothing large is stored). Only stations within ``RADIUS_KM`` of the DLG Bernburg-Strenzfeld site and
reference years ``>= FIRST_REF_YEAR`` are kept. The filtered rows are cached in
``config.CACHE_DIR / "dwd"`` and the tidy fixture ``disease_dwd_phenology_bernburg.csv`` is written
next to this script with columns::

    crop, station_id, station_name, lat, lon, dist_km, phase_id, bbch, phase, ref_year,
    harvest_year, date, quality_byte

DWD phase ids used: 10 sowing (BBCH 00), 12 emergence (BBCH 10), 15 begin of stem elongation
("Schossen", BBCH 31), 18 begin of heading (BBCH 51), 19 begin of milk ripeness (BBCH 75, wheat
only), 21 begin of yellow ripeness (BBCH 87), 24 harvest. ``harvest_year`` = ``ref_year`` + 1 for
autumn sowing / emergence records, else ``ref_year``.
"""
from __future__ import annotations

import io
import math
import sys
from pathlib import Path

import pandas as pd
import requests

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agroduet import config  # noqa: E402

DWD_BASE = "https://opendata.dwd.de/climate_environment/CDC"
CROP_FILES = {
    "winter_wheat": ("Winterweizen", "1925_2024"),
    "winter_barley": ("Wintergerste", "1926_2024"),
}
PHASES = {10: ("sowing", 0), 12: ("emergence", 10), 15: ("stem_elongation", 31),
          18: ("heading", 51), 19: ("milk", 75), 21: ("yellow_ripeness", 87), 24: ("harvest", None)}
RADIUS_KM = 50.0
FIRST_REF_YEAR = 2003
OUT_FILE = Path(__file__).resolve().parent / "disease_dwd_phenology_bernburg.csv"


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in km."""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def nearby_stations() -> pd.DataFrame:
    """DWD annual-reporter stations within RADIUS_KM of the DLG site."""
    resp = requests.get(f"{DWD_BASE}/help/PH_Beschreibung_Phaenologie_Stationen_Jahresmelder.txt", timeout=120)
    resp.raise_for_status()
    st = pd.read_csv(io.StringIO(resp.content.decode("latin-1")), sep=";", skipinitialspace=True)
    st.columns = [c.strip() for c in st.columns]
    st = st.drop_duplicates("Stations_id")
    site = config.SITES["dlg-bernburg"]
    st["dist_km"] = [
        _haversine_km(site.lat, site.lon, float(la), float(lo))
        for la, lo in zip(st["geograph.Breite"], st["geograph.Laenge"])
    ]
    near = st[st["dist_km"] <= RADIUS_KM].copy()
    near["Stationsname"] = near["Stationsname"].astype(str).str.strip()
    return near[["Stations_id", "Stationsname", "geograph.Breite", "geograph.Laenge", "dist_km"]]


def _stream_filter(url: str, station_ids: set[int]) -> list[str]:
    """Stream a DWD phenology text file and keep header + rows of the given stations/years."""
    kept: list[str] = []
    with requests.get(url, stream=True, timeout=600) as resp:
        resp.raise_for_status()
        header_done = False
        for raw in resp.iter_lines():
            line = raw.decode("latin-1").rstrip("\r\n")
            if not header_done:
                kept.append(line)
                header_done = True
                continue
            parts = line.split(";")
            try:
                sid, ref_year = int(parts[0]), int(parts[1])
            except (ValueError, IndexError):
                continue
            if sid in station_ids and ref_year >= FIRST_REF_YEAR:
                kept.append(line)
    return kept


def _cached_rows(crop: str, which: str, url: str, station_ids: set[int]) -> pd.DataFrame:
    """Filtered rows for one DWD file, cached under CACHE_DIR/dwd."""
    cache_dir = Path(config.CACHE_DIR) / "dwd"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / f"{crop}_{which}_near_bernburg.txt"
    if not cache_file.exists():
        cache_file.write_text("\n".join(_stream_filter(url, station_ids)) + "\n", encoding="utf-8")
    df = pd.read_csv(cache_file, sep=";", skipinitialspace=True, encoding="utf-8")
    df.columns = [c.strip() for c in df.columns]
    return df[df["Stations_id"].isin(station_ids) & (df["Referenzjahr"] >= FIRST_REF_YEAR)]


def build() -> pd.DataFrame:
    """Download/filter both crops and return the tidy fixture DataFrame."""
    near = nearby_stations()
    ids = set(int(s) for s in near["Stations_id"])
    frames = []
    for crop, (name, span) in CROP_FILES.items():
        base = f"{DWD_BASE}/observations_germany/phenology/annual_reporters/crops"
        hist = _cached_rows(crop, "hist", f"{base}/historical/PH_Jahresmelder_Landwirtschaft_Kulturpflanze_{name}_{span}_hist.txt", ids)
        akt = _cached_rows(crop, "akt", f"{base}/recent/PH_Jahresmelder_Landwirtschaft_Kulturpflanze_{name}_akt.txt", ids)
        df = pd.concat([hist, akt], ignore_index=True)
        df = df[df["Phase_id"].isin(PHASES.keys())]
        df = df.drop_duplicates(["Stations_id", "Referenzjahr", "Phase_id"], keep="last")
        df["crop"] = crop
        frames.append(df)
    df = pd.concat(frames, ignore_index=True)
    df["date"] = pd.to_datetime(df["Eintrittsdatum"].astype(str), format="%Y%m%d")
    autumn = df["Phase_id"].isin([10, 12]) & (df["date"].dt.month >= 7)
    df["harvest_year"] = df["Referenzjahr"] + autumn.astype(int)
    meta = near.set_index("Stations_id")
    out = pd.DataFrame({
        "crop": df["crop"],
        "station_id": df["Stations_id"].astype(int),
        "station_name": df["Stations_id"].map(meta["Stationsname"]),
        "lat": df["Stations_id"].map(meta["geograph.Breite"]).astype(float).round(4),
        "lon": df["Stations_id"].map(meta["geograph.Laenge"]).astype(float).round(4),
        "dist_km": df["Stations_id"].map(meta["dist_km"]).astype(float).round(1),
        "phase_id": df["Phase_id"].astype(int),
        "bbch": df["Phase_id"].map(lambda p: PHASES[p][1]),
        "phase": df["Phase_id"].map(lambda p: PHASES[p][0]),
        "ref_year": df["Referenzjahr"].astype(int),
        "harvest_year": df["harvest_year"].astype(int),
        "date": df["date"].dt.strftime("%Y-%m-%d"),
        "quality_byte": df["Eintrittsdatum_QB"].astype(int),
    })
    return out.sort_values(["crop", "harvest_year", "station_id", "phase_id"]).reset_index(drop=True)


def main() -> None:
    """Write tests/fixtures/disease_dwd_phenology_bernburg.csv."""
    out = build()
    out.to_csv(OUT_FILE, index=False)
    print(f"wrote {OUT_FILE.name}: {len(out)} rows, {out['station_id'].nunique()} stations, "
          f"harvest years {out['harvest_year'].min()}-{out['harvest_year'].max()}")


if __name__ == "__main__":
    main()
