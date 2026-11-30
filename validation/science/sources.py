# SPDX-License-Identifier: Apache-2.0
"""Independent reference data for the scientific validation (downloaded once, cached on disk).

All sources are public and official; every download is cached under ``<CACHE_DIR>/science/raw`` with a
``.meta.json`` sidecar (URL, retrieval time, size, SHA-256) and re-used afterwards (``config.OFFLINE``
= cache only). Nothing is transcribed by hand: all values are parsed from the original files.

* **DWD AMBAV soil moisture** (Deutscher Wetterdienst, Climate Data Center, "derived_germany/soil/daily",
  dataset ``urn:x-wmo:md:de.dwd.cdc::drvgermany-climate-daily-soil-daily-historical-v2``, CC BY 4.0):
  daily plant-available soil water (% nFK, 0-60 cm) simulated by the agrometeorological model AMBAV
  from the observations of station 445 *Bernburg/Saale (Nord)* (0.9 km from the DLG site). Column
  ``BFWL_AG`` = winter cereals on loamy silt (field capacity 37 vol-%, wilting point 13 vol-% per the
  DWD dataset description). Independent of ERA5/ERA5-Land and of AgroDuet.
* **DWD regional precipitation** (``regional_averages_DE/monthly/precipitation``): monthly area means of
  the state of Sachsen-Anhalt since 1881 (station-based grids).
* **DWD daily climate observations** of station 445 (``observations_germany/climate/daily/kl``):
  daily precipitation ``RSK`` (mm) and mean temperature ``TMK``.
* **DWD phenology, annual reporters** (``observations_germany/phenology/annual_reporters/crops``):
  winter wheat (object 202); the 141 MB historical file is streamed once and only the rows of stations
  within :data:`PHENO_RADIUS_KM` of the DLG site and reference years >= :data:`PHENO_FIRST_REF_YEAR` are
  kept.
* **Official crop yields** (Statistisches Landesamt Sachsen-Anhalt, tables "Hektarertraege ausgewaehlter
  Fruchtarten nach Jahren / nach Kreisen", xlsx): winter wheat dt/ha for the state (1996-2025) and the
  district Salzlandkreis (2006-2025), which contains Bernburg.
"""
from __future__ import annotations

import gzip
import io
import json
import math
import re
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import requests

from _common import SCIENCE_CACHE, config, sha256

USER_AGENT = "AgroDuet-lab-prototype/0.1 scientific-validation (python-requests)"
TIMEOUT_S = 120

DWD_CDC = "https://opendata.dwd.de/climate_environment/CDC"
DWD_SOIL_DIR = f"{DWD_CDC}/derived_germany/soil/daily/historical"
DWD_SOIL_STATIONS = f"{DWD_SOIL_DIR}/derived_germany_soil_daily_historical_stations_list.txt"
DWD_REGIONAL_RR = f"{DWD_CDC}/regional_averages_DE/monthly/precipitation/regional_averages_rr_{{month:02d}}.txt"
DWD_KL_DIR = f"{DWD_CDC}/observations_germany/climate/daily/kl/historical"
DWD_PHENO_DIR = f"{DWD_CDC}/observations_germany/phenology/annual_reporters/crops"
DWD_PHENO_HIST = f"{DWD_PHENO_DIR}/historical/PH_Jahresmelder_Landwirtschaft_Kulturpflanze_Winterweizen_1925_2024_hist.txt"
DWD_PHENO_AKT = f"{DWD_PHENO_DIR}/recent/PH_Jahresmelder_Landwirtschaft_Kulturpflanze_Winterweizen_akt.txt"
DWD_PHENO_STATIONS = f"{DWD_CDC}/help/PH_Beschreibung_Phaenologie_Stationen_Jahresmelder.txt"
STALA_TABLES = ("https://statistik.sachsen-anhalt.de/fileadmin/Bibliothek/Landesaemter/StaLa/startseite/Themen/"
                "Land_und_Forstwirtschaft__Fischerei/Tabellen/Wachstumsstand_und_Ernte")
STALA_YIELDS_YEARS = f"{STALA_TABLES}/Hektarertr%C3%A4ge-Feldfr%C3%BCchte_nach_Jahren_ab_2006.xlsx"
STALA_YIELDS_KREISE = f"{STALA_TABLES}/Hektarertr%C3%A4ge-Feldfr%C3%BCchte_nach_Kreisen_ab_2006.xlsx"
STALA_TABLE_PAGE = ("https://statistik.sachsen-anhalt.de/themen/wirtschaftsbereiche/land-und-forstwirtschaft-fischerei/"
                    "tabellen-wachstumsstand-und-ernte/page")

DWD_STATION_BERNBURG = 445
PHENO_RADIUS_KM = 50.0          # rows kept in the cache; the analysis uses <= 40 km (task) and reports 50 km
PHENO_FIRST_REF_YEAR = 1990


class SourceUnavailable(RuntimeError):
    """A reference file is neither cached nor downloadable (offline or network error)."""


# ------------------------------------------------------------------------------------------------
# cached download
# ------------------------------------------------------------------------------------------------
def _raw_dir() -> Path:
    d = SCIENCE_CACHE / "raw"
    d.mkdir(parents=True, exist_ok=True)
    return d


def fetch(url: str, name: str) -> Path:
    """Download ``url`` once to ``<cache>/science/raw/<name>`` (+ ``.meta.json``); return the path."""
    path = _raw_dir() / name
    meta_path = path.with_name(path.name + ".meta.json")
    if path.exists() and meta_path.exists():
        return path
    if config.OFFLINE:
        raise SourceUnavailable(f"{name} not cached and AGRODUET_OFFLINE=1")
    try:
        resp = requests.get(url, timeout=TIMEOUT_S, headers={"User-Agent": USER_AGENT})
        resp.raise_for_status()
    except requests.RequestException as exc:
        raise SourceUnavailable(f"download of {url} failed: {exc}") from exc
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(resp.content)
    tmp.replace(path)
    meta = {"url": url, "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "bytes": path.stat().st_size, "sha256": sha256(path),
            "last_modified": resp.headers.get("Last-Modified"), "content_type": resp.headers.get("Content-Type")}
    meta_path.write_text(json.dumps(meta, indent=1), encoding="utf-8")
    return path


def provenance(name: str) -> dict[str, Any]:
    """Sidecar metadata of a cached download (URL, retrieval time, SHA-256)."""
    meta_path = _raw_dir() / f"{name}.meta.json"
    if not meta_path.exists():
        return {"name": name, "cached": False}
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["name"] = name
    return meta


def _listing_match(url_dir: str, pattern: str, cache_name: str) -> str:
    """File name in a DWD directory listing matching ``pattern`` (listing cached as ``cache_name``)."""
    html = fetch(url_dir + "/", cache_name).read_text(encoding="utf-8", errors="replace")
    hits = sorted(set(re.findall(pattern, html)))
    if not hits:
        raise SourceUnavailable(f"no file matching {pattern} in {url_dir}")
    return hits[-1]


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in km."""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


# ------------------------------------------------------------------------------------------------
# DWD soil moisture (AMBAV) at Bernburg
# ------------------------------------------------------------------------------------------------
def dwd_soil_station(station_id: int = DWD_STATION_BERNBURG) -> pd.DataFrame:
    """Daily AMBAV output of one DWD station (index ``date``; columns as in the DWD file, -999 -> NaN)."""
    name = f"derived_germany_soil_daily_historical_v2_{station_id}.txt.gz"
    path = fetch(f"{DWD_SOIL_DIR}/{name}", name)
    with gzip.open(path, "rt", encoding="latin-1") as fh:
        df = pd.read_csv(fh, sep=";", skipinitialspace=True)
    df.columns = [c.strip() for c in df.columns]
    df = df.drop(columns=[c for c in df.columns if c.lower() == "eor" or c.startswith("Unnamed")])
    df["date"] = pd.to_datetime(df["Datum"].astype(str), format="%Y%m%d")
    df = df.set_index("date").drop(columns=["Datum"])
    df = df.apply(pd.to_numeric, errors="coerce").replace(-999.0, np.nan)
    return df


def dwd_soil_station_meta(station_id: int = DWD_STATION_BERNBURG) -> dict[str, Any]:
    """Name, height and coordinates of a DWD soil-model station (from the DWD station list)."""
    path = fetch(DWD_SOIL_STATIONS, "derived_germany_soil_daily_historical_stations_list.txt")
    for line in path.read_text(encoding="latin-1").splitlines()[1:]:
        parts = [p.strip() for p in line.split(";")]
        if parts and parts[0].isdigit() and int(parts[0]) == station_id:
            return {"station_id": station_id, "height_m": float(parts[1]), "lat": float(parts[2]),
                    "lon": float(parts[3]), "name": parts[4], "state": parts[5] if len(parts) > 5 else None}
    raise SourceUnavailable(f"station {station_id} not in the DWD soil station list")


# ------------------------------------------------------------------------------------------------
# DWD regional precipitation (state means)
# ------------------------------------------------------------------------------------------------
def dwd_regional_precip(months: tuple[int, ...] = (4, 5, 6, 7), region: str = "Sachsen-Anhalt") -> pd.DataFrame:
    """Monthly precipitation area means (mm) of ``region``: index year, one column per month."""
    cols = {}
    for m in months:
        name = f"regional_averages_rr_{m:02d}.txt"
        path = fetch(DWD_REGIONAL_RR.format(month=m), name)
        lines = path.read_text(encoding="latin-1").splitlines()
        df = pd.read_csv(io.StringIO("\n".join(lines[1:])), sep=";")
        df.columns = [c.strip() for c in df.columns]
        if region not in df.columns:
            raise SourceUnavailable(f"region {region!r} not in {name}")
        cols[m] = pd.Series(pd.to_numeric(df[region], errors="coerce").to_numpy(), index=df["Jahr"].astype(int))
    return pd.DataFrame(cols)


# ------------------------------------------------------------------------------------------------
# DWD daily climate observations (station)
# ------------------------------------------------------------------------------------------------
def dwd_daily_kl(station_id: int = DWD_STATION_BERNBURG) -> pd.DataFrame:
    """Daily climate observations of a DWD station (historical archive): ``RSK`` precipitation (mm),
    ``TMK`` mean temperature (degC), quality level ``QN_4``; -999 -> NaN."""
    fname = _listing_match(DWD_KL_DIR, rf"tageswerte_KL_{station_id:05d}_\d{{8}}_\d{{8}}_hist\.zip",
                           "dwd_kl_daily_historical_listing.html")
    path = fetch(f"{DWD_KL_DIR}/{fname}", fname)
    with zipfile.ZipFile(path) as z:
        member = [n for n in z.namelist() if n.startswith("produkt_klima_tag")][0]
        text = z.read(member).decode("latin-1")
    df = pd.read_csv(io.StringIO(text), sep=";", skipinitialspace=True)
    df.columns = [c.strip() for c in df.columns]
    df["date"] = pd.to_datetime(df["MESS_DATUM"].astype(str), format="%Y%m%d")
    df = df.set_index("date")
    keep = [c for c in ("QN_4", "RSK", "RSKF", "TMK", "TXK", "TNK", "UPM") if c in df.columns]
    out = df[keep].apply(pd.to_numeric, errors="coerce").replace(-999.0, np.nan)
    out.attrs["file"] = fname
    return out


# ------------------------------------------------------------------------------------------------
# DWD phenology (annual reporters, winter wheat)
# ------------------------------------------------------------------------------------------------
def dwd_pheno_stations() -> pd.DataFrame:
    """DWD phenology annual-reporter stations with distance (km) to the DLG Bernburg site."""
    path = fetch(DWD_PHENO_STATIONS, "PH_Beschreibung_Phaenologie_Stationen_Jahresmelder.txt")
    st = pd.read_csv(path, sep=";", skipinitialspace=True, encoding="latin-1")
    st.columns = [c.strip() for c in st.columns]
    st = st.drop_duplicates("Stations_id")
    site = config.SITES["dlg-bernburg"]
    st["dist_km"] = [haversine_km(site.lat, site.lon, float(a), float(b))
                     for a, b in zip(st["geograph.Breite"], st["geograph.Laenge"])]
    st["Stationsname"] = st["Stationsname"].astype(str).str.strip()
    return st


def _stream_filter(url: str, station_ids: set[int], first_ref_year: int) -> tuple[list[str], dict[str, Any]]:
    """Stream a (large) DWD phenology file; keep the header and rows of ``station_ids``."""
    kept: list[str] = []
    n_lines = 0
    with requests.get(url, stream=True, timeout=600, headers={"User-Agent": USER_AGENT}) as resp:
        resp.raise_for_status()
        info = {"url": url, "last_modified": resp.headers.get("Last-Modified"),
                "content_length": resp.headers.get("Content-Length")}
        for raw in resp.iter_lines():
            line = raw.decode("latin-1").rstrip("\r\n")
            n_lines += 1
            if n_lines == 1:
                kept.append(line)
                continue
            parts = line.split(";")
            try:
                sid, ref_year = int(parts[0]), int(parts[1])
            except (ValueError, IndexError):
                continue
            if sid in station_ids and ref_year >= first_ref_year:
                kept.append(line)
    info.update({"lines_scanned": n_lines, "rows_kept": len(kept) - 1,
                 "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    return kept, info


def dwd_pheno_winter_wheat(radius_km: float = PHENO_RADIUS_KM, first_ref_year: int = PHENO_FIRST_REF_YEAR
                           ) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Raw DWD winter-wheat phenology rows (historical + recent) of stations within ``radius_km``.

    Returns (rows with columns ``Stations_id, Referenzjahr, Phase_id, Eintrittsdatum, Eintrittsdatum_QB,
    Qualitaetsniveau``, provenance dict). The filtered rows are cached as
    ``<cache>/science/raw/dwd_pheno_winter_wheat_<which>_r<radius>_ref<year>.txt``.
    """
    stations = dwd_pheno_stations()
    ids = set(int(s) for s in stations.loc[stations["dist_km"] <= radius_km, "Stations_id"])
    frames, prov = [], {}
    for which, url in (("hist", DWD_PHENO_HIST), ("akt", DWD_PHENO_AKT)):
        name = f"dwd_pheno_winter_wheat_{which}_r{int(radius_km)}_ref{first_ref_year}.txt"
        path = _raw_dir() / name
        meta_path = path.with_name(name + ".meta.json")
        if not (path.exists() and meta_path.exists()):
            if config.OFFLINE:
                raise SourceUnavailable(f"{name} not cached and AGRODUET_OFFLINE=1")
            try:
                lines, info = _stream_filter(url, ids, first_ref_year)
            except requests.RequestException as exc:
                raise SourceUnavailable(f"download of {url} failed: {exc}") from exc
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            info.update({"bytes_cached": path.stat().st_size, "sha256_cached_rows": sha256(path),
                         "radius_km": radius_km, "first_ref_year": first_ref_year})
            meta_path.write_text(json.dumps(info, indent=1), encoding="utf-8")
        prov[which] = json.loads(meta_path.read_text(encoding="utf-8"))
        df = pd.read_csv(path, sep=";", skipinitialspace=True, encoding="utf-8")
        df.columns = [c.strip() for c in df.columns]
        df = df[[c for c in df.columns if c and c.lower() != "eor" and not c.startswith("Unnamed")]]
        df["file"] = which
        frames.append(df)
    rows = pd.concat(frames, ignore_index=True)
    rows = rows[rows["Stations_id"].isin(ids) & (rows["Referenzjahr"] >= first_ref_year)]
    prov["stations_list"] = provenance("PH_Beschreibung_Phaenologie_Stationen_Jahresmelder.txt")
    return rows, prov


# ------------------------------------------------------------------------------------------------
# official yields (Statistisches Landesamt Sachsen-Anhalt, xlsx)
# ------------------------------------------------------------------------------------------------
_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
       "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
       "pr": "http://schemas.openxmlformats.org/package/2006/relationships"}


def _col_index(ref: str) -> int:
    n = 0
    for ch in re.match(r"[A-Z]+", ref).group(0):
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def read_xlsx(path: Path) -> dict[str, list[list[Any]]]:
    """Minimal xlsx reader (standard library only): ``{sheet name: rows of cell values (str/None)}``."""
    with zipfile.ZipFile(path) as z:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in z.namelist():
            root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in root.findall("m:si", _NS):
                shared.append("".join(t.text or "" for t in si.iter(f"{{{_NS['m']}}}t")))
        wb = ET.fromstring(z.read("xl/workbook.xml"))
        rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
        target = {r.get("Id"): r.get("Target") for r in rels.findall("pr:Relationship", _NS)}
        out: dict[str, list[list[Any]]] = {}
        for sh in wb.find("m:sheets", _NS).findall("m:sheet", _NS):
            t = target[sh.get(f"{{{_NS['r']}}}id")].lstrip("/")
            t = t if t.startswith("xl/") else "xl/" + t
            root = ET.fromstring(z.read(t))
            rows = []
            for row in root.iter(f"{{{_NS['m']}}}row"):
                vals: dict[int, Any] = {}
                for c in row.findall("m:c", _NS):
                    v = c.find("m:v", _NS)
                    if c.get("t") == "s" and v is not None:
                        val = shared[int(v.text)]
                    elif c.get("t") == "inlineStr":
                        val = "".join(x.text or "" for x in c.iter(f"{{{_NS['m']}}}t"))
                    else:
                        val = v.text if v is not None else None
                    vals[_col_index(c.get("r"))] = val
                if vals:
                    rows.append([vals.get(i) for i in range(max(vals) + 1)])
            out[sh.get("name")] = rows
    return out


def _num(value: Any) -> float:
    """Parse a cell: '69,7' / '63.1' / 72.5 -> float; '.', '-', '/', None -> NaN."""
    if value is None:
        return float("nan")
    s = str(value).strip().replace(" ", "")
    if s in {"", ".", "-", "/", "x", "X", "…"}:
        return float("nan")
    s = s.strip("()")
    if "," in s and "." not in s:
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return float("nan")


def _norm(text: Any) -> str:
    return re.sub(r"[\s\-]+", "", str(text or "")).lower()


def stala_winter_wheat_yields() -> tuple[pd.DataFrame, dict[str, Any]]:
    """Official winter-wheat yields (dt/ha): columns ``sachsen_anhalt`` (1996-2025), ``salzlandkreis``
    (2006-2025), plus a provenance dict. Parsed from the two StaLa xlsx tables."""
    p_years = fetch(STALA_YIELDS_YEARS, "stala_hektarertraege_nach_jahren_ab_2006.xlsx")
    p_kreise = fetch(STALA_YIELDS_KREISE, "stala_hektarertraege_nach_kreisen_ab_2006.xlsx")
    land: dict[int, float] = {}
    for sheet, rows in read_xlsx(p_years).items():
        header = next((r for r in rows if r and any(str(c or "").strip() == "Einheit" for c in r)), None)
        if header is None:
            continue
        year_cols = {i: int(str(c).strip()) for i, c in enumerate(header) if re.fullmatch(r"\s*\d{4}\s*", str(c or ""))}
        for r in rows:
            label = " ".join(str(c) for c in r[:2] if c)
            if "winterweizen" in _norm(label):
                for i, y in year_cols.items():
                    if i < len(r) and np.isfinite(_num(r[i])):
                        land.setdefault(y, _num(r[i]))
    kreis: dict[int, float] = {}
    land_from_kreise: dict[int, float] = {}
    for sheet, rows in read_xlsx(p_kreise).items():
        m = re.search(r"(\d{4})", sheet)
        if not m:
            continue
        year = int(m.group(1))
        header = next((r for r in rows if r and any("winterweizen" in _norm(c) for c in r)), None)
        if header is None:
            continue
        col = next(i for i, c in enumerate(header) if "winterweizen" in _norm(c))
        for r in rows:
            name = str(r[0] or "").strip() if r else ""
            if name == "Salzlandkreis" and col < len(r):
                kreis[year] = _num(r[col])
            if name == "Sachsen-Anhalt" and col < len(r):
                land_from_kreise[year] = _num(r[col])
    years = sorted(set(land) | set(kreis))
    df = pd.DataFrame({"sachsen_anhalt": [land.get(y, np.nan) for y in years],
                       "salzlandkreis": [kreis.get(y, np.nan) for y in years]}, index=pd.Index(years, name="year"))
    common = sorted(set(land) & set(land_from_kreise))
    diffs = [abs(land[y] - land_from_kreise[y]) for y in common if np.isfinite(land_from_kreise[y])]
    prov = {"tables_page": STALA_TABLE_PAGE,
            "by_year": provenance("stala_hektarertraege_nach_jahren_ab_2006.xlsx"),
            "by_district": provenance("stala_hektarertraege_nach_kreisen_ab_2006.xlsx"),
            "consistency_state_value_in_both_tables": {"years_compared": len(diffs),
                                                         "max_abs_diff_dt_ha": max(diffs) if diffs else None}}
    return df, prov
