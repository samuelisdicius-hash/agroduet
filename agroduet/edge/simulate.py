# SPDX-License-Identifier: Apache-2.0
"""Sensor-stream simulator and outage / restart scenario runner for the edge tier.

The simulator drives *real* :class:`~agroduet.edge.node.EdgeNode` objects (real SQLite buffer, real
rules, real transports) with a synthetic but physically consistent 15-minute sensor stream, or with
an hourly weather CSV in the contract format (``time,temp,rh,precip,dewpoint,wind,leaf_wet[,sm_0_7]``)
replayed at 15-minute resolution. Uplink outages are injected with
:class:`~agroduet.edge.transport.FlakyTransport` on a simulated clock, so a 72-hour scenario runs in
seconds while every timestamp, backoff decision and outage window is evaluated in simulated time.

What is synthetic (honest labelling)
------------------------------------
Synthetic series are *plausible*, not observations: annual/diurnal temperature cycles with an AR(1)
day-to-day anomaly, dewpoint-based relative humidity (Magnus formula), random rain events, a
Haurwitz-type clear-sky irradiance with random cloudiness, a toy soil-water bucket, and barometric
station pressure. In replay mode, temperature, humidity, precipitation, wind, leaf wetness (the
contract proxy rh >= 90 % or precip >= 0.1 mm) and topsoil moisture come from the CSV; irradiance,
pressure, soil temperature and deeper soil moisture remain synthetic. ``SensorStream.provenance``
reports this per variable. ``--replay auto`` uses ``tests/fixtures/weather_hourly_dlg_2024.csv``
(B1, ERA5 via Open-Meteo, 2024-03-01..07-31) when it exists and covers the window, otherwise the
synthetic stream; the CSV's local time is converted with the fixed UTC offset recorded in
``weather_fixtures_meta.json`` ("local standard time UTC+1, no DST") or else the site time zone.

Channels: ``EdgeVariable`` (``agroduet.models``) defines 11 variables. The default 12-channel layout
is a gateway with the 11-variable weather station (``device_id``) plus a second leaf-wetness sensor
in the lower canopy, which is a separate device (``{device_id}-lwc``) because ``EdgeEvent`` has no
sensor-position field. All throughput figures in the report are measured on the machine that runs
the simulation (not on Raspberry Pi hardware unless run there).
"""
from __future__ import annotations

import gzip
import json
import shutil
import tempfile
import time
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field, fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pandas as pd

from .. import config
from ..models import EdgeAlert, EdgeEvent, Site
from .buffer import RingBuffer
from .node import EdgeNode
from .transport import (FlakyTransport, HttpTransport, IoTOTransport, MemoryTransport, MqttTransport,
                        Transport, describe_transport, encode_events)

__all__ = ["Reading", "SensorStream", "SimulationConfig", "SimClock", "run_simulation",
           "payload_sizes", "STATION_CHANNELS", "load_hourly_csv"]

UTC = timezone.utc

#: The 11 ``EdgeVariable`` values of the weather station with their canonical units.
STATION_CHANNELS: tuple[tuple[str, str], ...] = (
    ("air_temperature", "degC"), ("relative_humidity", "%"), ("precipitation", "mm"),
    ("leaf_wetness", "1"), ("soil_moisture_10cm", "m3 m-3"), ("soil_moisture_30cm", "m3 m-3"),
    ("soil_moisture_50cm", "m3 m-3"), ("soil_temperature_10cm", "degC"), ("wind_speed", "m s-1"),
    ("solar_radiation", "W m-2"), ("air_pressure", "hPa"),
)

# Synthetic annual temperature cycle per country: (annual mean degC, half amplitude degC).
# DE: site notes give 10.1 degC annual mean; amplitude is a heuristic for central Germany.
_CLIMATE = {"DE": (10.1, 9.5), "CY": (19.0, 7.5)}


@dataclass(frozen=True)
class Reading:
    device_id: str
    variable: str
    value: float
    unit: str


class SimClock:
    """Mutable simulated UTC clock (callable, as expected by EdgeNode/FlakyTransport)."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


# ============================================================================== sensor stream
def _solar_cos_zenith(times: pd.DatetimeIndex, lat: float, lon: float) -> np.ndarray:
    """Cosine of the solar zenith angle (declination approximation, no equation of time)."""
    doy = times.day_of_year.to_numpy()
    hours = (times.hour + times.minute / 60.0).to_numpy()
    decl = np.radians(23.44) * np.sin(2 * np.pi * (284 + doy) / 365.0)
    solar_time = hours + lon / 15.0
    omega = np.radians(15.0 * (solar_time - 12.0))
    phi = np.radians(lat)
    return np.sin(phi) * np.sin(decl) + np.cos(phi) * np.cos(decl) * np.cos(omega)


def _clear_sky_ghi(cos_z: np.ndarray) -> np.ndarray:
    """Haurwitz-type clear-sky global irradiance in W m-2 (synthetic data only)."""
    cz = np.clip(cos_z, 0.0, None)
    with np.errstate(divide="ignore", invalid="ignore"):
        ghi = np.where(cz > 0.01, 1098.0 * cz * np.exp(-0.057 / np.maximum(cz, 0.01)), 0.0)
    return ghi


def _rh_from_dewpoint(t: np.ndarray, td: np.ndarray) -> np.ndarray:
    """Relative humidity (%) from temperature and dewpoint, Magnus form (a=17.625, b=243.04)."""
    a, b = 17.625, 243.04
    rh = 100.0 * np.exp(a * td / (b + td)) / np.exp(a * t / (b + t))
    return np.clip(rh, 1.0, 100.0)


def fixture_utc_offset(path: str | Path) -> float | None:
    """``utc_offset_hours`` recorded for ``path`` in ``weather_fixtures_meta.json`` (B1), if any."""
    meta = Path(path).with_name("weather_fixtures_meta.json")
    try:
        info = json.loads(meta.read_text(encoding="utf-8"))["files"][Path(path).name]
        return float(info["utc_offset_hours"])
    except (OSError, KeyError, TypeError, ValueError):
        return None


def load_hourly_csv(path: str | Path, tz: str, utc_offset_hours: float | None = None) -> pd.DataFrame:
    """Read an hourly weather CSV in the contract format and convert its local time to UTC.

    The ``time`` column is tz-naive local time (contract). With ``utc_offset_hours`` (e.g. the
    "local standard time UTC+1, no DST" documented for the B1 fixtures) a fixed offset is removed;
    otherwise the IANA zone ``tz`` is applied (ambiguous/non-existent DST hours are dropped).
    Duplicate UTC stamps are removed.
    """
    df = pd.read_csv(path, parse_dates=["time"]).set_index("time").sort_index()
    if utc_offset_hours is not None:
        df.index = (df.index - pd.Timedelta(hours=utc_offset_hours)).tz_localize("UTC")
    else:
        df.index = df.index.tz_localize(tz, ambiguous="NaT", nonexistent="NaT")
        df = df[~df.index.isna()]
        df.index = df.index.tz_convert("UTC")
    df = df[~df.index.duplicated(keep="first")]
    required = {"temp", "rh", "precip"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"{path}: missing columns {sorted(missing)}")
    return df


class SensorStream:
    """Iterate ``(timestamp, [Reading, ...])`` for every sensor interval.

    Args:
        site: site metadata (lat/lon/elevation/country/timezone).
        start: first record time (UTC).
        hours: duration.
        interval_minutes: record interval.
        seed: RNG seed (synthetic parts are reproducible).
        replay: optional hourly DataFrame (UTC index) from :func:`load_hourly_csv`.
        device_id: station device id.
        channels: 11 (station only) or 12 (+ lower-canopy leaf-wetness device).
    """

    def __init__(self, site: Site, start: datetime, hours: float, *, interval_minutes: int = 15,
                 seed: int = 42, replay: pd.DataFrame | None = None, replay_name: str = "",
                 device_id: str = "dlg-edge-01", channels: int = 12) -> None:
        if channels not in (11, 12):
            raise ValueError("channels must be 11 or 12")
        self.site = site
        self.start = start.astimezone(UTC)
        self.interval = interval_minutes
        n = int(round(hours * 60 / interval_minutes))
        self.times = pd.date_range(self.start, periods=n, freq=f"{interval_minutes}min", tz="UTC")
        self.device_id = device_id
        self.lwc_device_id = f"{device_id}-lwc" if channels == 12 else None
        self.rng = np.random.default_rng(seed)
        self.provenance: dict[str, str] = {var: "synthetic" for var, _ in STATION_CHANNELS}
        self.data = self._synthetic()
        if replay is not None:
            self._apply_replay(replay, replay_name or "csv")
        self._derive_leaf_wetness()

    # ---- synthetic generator
    def _synthetic(self) -> pd.DataFrame:
        t = self.times
        rng = self.rng
        n = len(t)
        step_h = self.interval / 60.0
        lat, lon = self.site.lat, self.site.lon
        cos_z = _solar_cos_zenith(t, lat, lon)
        solar_hour = (t.hour + t.minute / 60.0).to_numpy() + lon / 15.0
        day_idx = ((t - t[0].normalize()).days).to_numpy() if n else np.array([], dtype=int)
        n_days = int(day_idx.max()) + 1 if n else 0
        mean_c, amp_c = _CLIMATE.get(self.site.country, _CLIMATE["DE"])
        doy0 = t[0].day_of_year if n else 1
        # day-level random weather (AR(1) anomaly, amplitude, dewpoint depression, cloudiness)
        anom = np.zeros(n_days)
        for d in range(n_days):
            anom[d] = (0.7 * anom[d - 1] if d else 0.0) + rng.normal(0.0, 1.5)
        base = mean_c + amp_c * np.sin(2 * np.pi * ((doy0 + np.arange(n_days)) - 105) / 365.0)
        tmean_d = base + anom
        amp_d = rng.uniform(4.0, 7.0, n_days)
        dep_d = rng.uniform(1.5, 5.0, n_days)
        cloud_d = rng.uniform(0.15, 0.6, n_days)
        # rain events: Poisson starts per hour, 2-8 h long, 0.3-2.5 mm/h
        rain = np.zeros(n)
        k = 0
        while k < n:
            if rng.random() < 0.025 * step_h:
                dur = int(rng.uniform(2.0, 8.0) / step_h)
                rate = rng.uniform(0.3, 2.5) * step_h
                rain[k:k + dur] = np.round(rate * rng.uniform(0.5, 1.5, len(rain[k:k + dur])), 1)
                k += dur
            k += 1
        raining = rain > 0
        amp = amp_d[day_idx] * np.where(raining, 0.4, 1.0)
        temp = tmean_d[day_idx] + amp * np.cos(2 * np.pi * (solar_hour - 15.0) / 24.0)
        temp += rng.normal(0.0, 0.2, n)
        td = tmean_d[day_idx] - dep_d[day_idx] + rng.normal(0.0, 0.3, n)
        td = np.where(raining, temp - 0.3, np.minimum(td, temp))
        rh = _rh_from_dewpoint(temp, td)
        cloud = np.clip(cloud_d[day_idx] + np.where(raining, 0.5, 0.0), 0.0, 0.95)
        ghi = _clear_sky_ghi(cos_z) * (1.0 - 0.75 * cloud)
        wind = np.clip(1.6 + 1.6 * np.clip(cos_z, 0, None) + rng.normal(0.0, 0.4, n), 0.0, None)
        p0 = 1013.25 * (1.0 - 2.25577e-5 * (self.site.elevation_m or 0.0)) ** 5.25588
        hours_since = np.arange(n) * step_h
        pressure = p0 + 4.0 * np.sin(2 * np.pi * hours_since / 96.0 + rng.uniform(0, 2 * np.pi))
        pressure += rng.normal(0.0, 0.2, n)
        soil_t = tmean_d[day_idx] + 0.45 * amp_d[day_idx] * np.cos(2 * np.pi * (solar_hour - 17.0) / 24.0)
        # toy soil-water bucket (synthetic): ET from irradiance, rain infiltration, slow redistribution
        et = 0.0007 * ghi * step_h  # mm per interval (~4 mm/day for a sunny late-spring day)
        sm10, sm30, sm50 = np.empty(n), np.empty(n), np.empty(n)
        s10, s30, s50 = 0.26, 0.28, 0.30
        for i in range(n):
            s10 += 0.9 * rain[i] / 200.0 - 0.4 * et[i] / 200.0
            s30 += 0.05 * step_h * (s10 - s30) - 0.35 * et[i] / 300.0
            s50 += 0.02 * step_h * (s30 - s50) - 0.25 * et[i] / 300.0
            s10, s30, s50 = (float(np.clip(s, 0.08, 0.42)) for s in (s10, s30, s50))
            sm10[i], sm30[i], sm50[i] = s10, s30, s50
        return pd.DataFrame({
            "air_temperature": np.round(temp, 2), "relative_humidity": np.round(rh, 1),
            "precipitation": rain, "soil_moisture_10cm": np.round(sm10, 4),
            "soil_moisture_30cm": np.round(sm30, 4), "soil_moisture_50cm": np.round(sm50, 4),
            "soil_temperature_10cm": np.round(soil_t, 2), "wind_speed": np.round(wind, 2),
            "solar_radiation": np.round(ghi, 1), "air_pressure": np.round(pressure, 1),
        }, index=t)

    # ---- replay of an hourly CSV
    def _apply_replay(self, hourly: pd.DataFrame, name: str) -> None:
        t = self.times
        lo, hi = t[0] - pd.Timedelta(hours=2), t[-1] + pd.Timedelta(hours=2)
        h = hourly.loc[(hourly.index >= lo) & (hourly.index <= hi)]
        if len(h) < 2 or h.index[0] > t[0] or h.index[-1] < t[-1]:
            raise ValueError(f"replay file {name} does not cover {t[0]} .. {t[-1]}")
        def interp(col: str) -> np.ndarray:
            s = h[col].astype(float)
            u = s.reindex(s.index.union(t)).interpolate(method="time").reindex(t)
            return u.to_numpy()
        df = self.data
        df["air_temperature"] = np.round(interp("temp"), 2)
        df["relative_humidity"] = np.clip(np.round(interp("rh"), 1), 0.0, 100.0)
        for var, col in (("air_temperature", "temp"), ("relative_humidity", "rh")):
            self.provenance[var] = f"replay:{name}:{col}"
        if "wind" in h:
            df["wind_speed"] = np.round(np.clip(interp("wind"), 0, None), 2)
            self.provenance["wind_speed"] = f"replay:{name}:wind"
        # hourly sums/flags refer to the preceding hour -> slot (h-1, h] takes hour h's value
        bucket = t.ceil("h")
        per_slot = 60.0 / self.interval
        precip_h = h["precip"].astype(float).reindex(bucket).fillna(0.0).to_numpy()
        df["precipitation"] = np.round(precip_h / per_slot, 2)
        self.provenance["precipitation"] = f"replay:{name}:precip/{int(per_slot)}"
        if "leaf_wet" in h:
            self._replay_lw = h["leaf_wet"].astype(float).reindex(bucket).fillna(0.0).to_numpy()
            self.provenance["leaf_wetness"] = f"replay:{name}:leaf_wet (contract proxy)"
        if "sm_0_7" in h and h["sm_0_7"].notna().any():
            sm = np.round(interp("sm_0_7"), 4)
            df["soil_moisture_10cm"] = sm
            self.provenance["soil_moisture_10cm"] = f"replay:{name}:sm_0_7 (0-7 cm layer)"
            # deeper layers relax towards the replayed topsoil (synthetic)
            s30, s50 = float(sm[0]), float(sm[0])
            step_h = self.interval / 60.0
            out30, out50 = np.empty(len(t)), np.empty(len(t))
            for i, s10 in enumerate(sm):
                s30 += 0.05 * step_h * (s10 - s30)
                s50 += 0.02 * step_h * (s30 - s50)
                out30[i], out50[i] = s30, s50
            df["soil_moisture_30cm"], df["soil_moisture_50cm"] = np.round(out30, 4), np.round(out50, 4)
        # irradiance: clear-sky scaled by a humidity-based cloudiness proxy (synthetic heuristic)
        cos_z = _solar_cos_zenith(t, self.site.lat, self.site.lon)
        cloud = np.clip((df["relative_humidity"].to_numpy() - 60.0) / 40.0, 0.0, 1.0)
        df["solar_radiation"] = np.round(_clear_sky_ghi(cos_z) * (1.0 - 0.7 * cloud), 1)
        tm = pd.Series(df["air_temperature"].to_numpy(), index=t).rolling("24h", min_periods=1).mean()
        df["soil_temperature_10cm"] = np.round(
            tm.to_numpy() + 0.45 * (df["air_temperature"].to_numpy() - tm.to_numpy()), 2)

    def _derive_leaf_wetness(self) -> None:
        df = self.data
        rh = df["relative_humidity"].to_numpy()
        rain = df["precipitation"].to_numpy()
        ghi = df["solar_radiation"].to_numpy()
        replay_lw = getattr(self, "_replay_lw", None)
        upper = np.zeros(len(df))
        lower = np.zeros(len(df))
        for i in range(len(df)):
            if replay_lw is not None:
                wet = replay_lw[i] >= 0.5
            else:
                wet = rain[i] > 0 or rh[i] >= 92.0 or (i > 0 and upper[i - 1] > 0 and ghi[i] < 150 and rh[i] >= 85)
            upper[i] = 1.0 if wet else 0.0
            # lower canopy dries later (synthetic)
            lower[i] = 1.0 if (wet or (i > 0 and lower[i - 1] > 0 and rh[i] >= 80.0)) else 0.0
        df["leaf_wetness"] = upper
        df["leaf_wetness_lower"] = lower
        if self.lwc_device_id:
            self.provenance["leaf_wetness_lower_canopy"] = "synthetic (derived from upper canopy)"

    def __len__(self) -> int:
        return len(self.times)

    @property
    def channels(self) -> int:
        return len(STATION_CHANNELS) + (1 if self.lwc_device_id else 0)

    def __iter__(self) -> Iterator[tuple[datetime, list[Reading]]]:
        cols = {var: self.data[var].to_numpy() for var, _ in STATION_CHANNELS}
        lower = self.data["leaf_wetness_lower"].to_numpy()
        for i, ts in enumerate(self.times):
            readings = [Reading(self.device_id, var, float(cols[var][i]), unit)
                        for var, unit in STATION_CHANNELS]
            if self.lwc_device_id:
                readings.append(Reading(self.lwc_device_id, "leaf_wetness", float(lower[i]), "1"))
            yield ts.to_pydatetime(), readings


# ============================================================================== payload sizes
def payload_sizes(events: Sequence[EdgeEvent], batch_size: int = 500) -> dict[str, Any]:
    """JSON / gzip-JSON bytes per device per full UTC day for three batching patterns.

    * ``per_record_time``: one request per record time (online node syncing every interval),
    * ``batch_<n>``: batches of ``batch_size`` events (catch-up after an outage),
    * ``daily_batch``: one request per day (best case).
    Only complete days (all intervals present) are counted; values are means over those days.
    """
    by_dev_day: dict[tuple[str, str], list[EdgeEvent]] = defaultdict(list)
    for ev in events:
        by_dev_day[(ev.device_id, ev.ts.astimezone(UTC).date().isoformat())].append(ev)
    per_device: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    counts: dict[str, list[int]] = defaultdict(list)
    for (dev, _day), evs in by_dev_day.items():
        counts[dev].append(len(evs))
    for (dev, day), evs in sorted(by_dev_day.items()):
        if len(evs) < max(counts[dev]):
            continue  # incomplete day
        evs = sorted(evs, key=lambda e: e.seq)
        groups: dict[datetime, list[EdgeEvent]] = defaultdict(list)
        for ev in evs:
            groups[ev.ts].append(ev)
        patterns = {
            "per_record_time": list(groups.values()),
            f"batch_{batch_size}": [evs[i:i + batch_size] for i in range(0, len(evs), batch_size)],
            "daily_batch": [evs],
        }
        for name, batches in patterns.items():
            raw = [encode_events(b) for b in batches]
            per_device[dev][f"{name}_json"].append(sum(len(r) for r in raw))
            per_device[dev][f"{name}_gzip"].append(
                sum(len(gzip.compress(r, compresslevel=6, mtime=0)) for r in raw))
        per_device[dev]["events"].append(len(evs))
    return {dev: {k: round(float(np.mean(v)), 1) for k, v in vals.items()} | {"full_days": len(vals["events"])}
            for dev, vals in per_device.items()}


# ============================================================================== scenario runner
@dataclass
class SimulationConfig:
    """Parameters of one simulated edge scenario (all times in hours since ``start``)."""
    hours: float = 72.0
    interval_minutes: int = 15
    start: datetime = datetime(2024, 5, 20, tzinfo=UTC)
    outages_h: list[tuple[float, float]] = field(default_factory=lambda: [(24.0, 60.0)])
    restart_at_h: float | None = None
    device_id: str = "dlg-edge-01"
    channels: int = 12
    site_id: str = "dlg-bernburg"
    crop: str | None = "winter_wheat"
    seed: int = 42
    replay: str | None = "auto"
    replay_utc_offset: float | None = None   # fixed offset of the CSV's local time (None = meta/tz)
    failure_rate: float = 0.0
    ack_loss_rate: float = 0.0
    db_path: str | None = None
    capacity: int = 100_000
    batch_size: int = 500
    api: str | None = None
    gzip: bool = False
    mqtt: str | None = None
    mqtt_tls: bool = False
    mqtt_ca: str | None = None
    ioto: bool = False                  # NOSTRADAMUS IoTO via env-configured IoTOAdapter
    receiver: Transport | None = None   # inject the "cloud" receiver (tests); default MemoryTransport

    @classmethod
    def from_cli(cls, args: Any) -> "SimulationConfig":
        start = cls.start
        if args.start:
            start = datetime.fromisoformat(args.start.replace("Z", "+00:00"))
            start = start.replace(tzinfo=UTC) if start.tzinfo is None else start.astimezone(UTC)
        return cls(hours=args.hours, interval_minutes=args.interval,
                   start=start, outages_h=list(args.outage) if args.outage else [],
                   restart_at_h=args.restart_at, device_id=args.device_id, channels=args.channels,
                   site_id=args.site, crop=args.crop or None, seed=args.seed,
                   replay=None if args.replay in ("none", "", None) else args.replay,
                   replay_utc_offset=args.replay_utc_offset,
                   failure_rate=args.failure_rate, ack_loss_rate=args.ack_loss_rate, db_path=args.db,
                   capacity=args.capacity, batch_size=args.batch_size, api=args.api, gzip=args.gzip,
                   mqtt=args.mqtt, ioto=args.ioto, mqtt_tls=bool(getattr(args, "mqtt_tls", False)),
                   mqtt_ca=getattr(args, "mqtt_ca", None))


def _resolve_replay(cfg: SimulationConfig, site: Site) -> tuple[pd.DataFrame | None, str]:
    if cfg.replay is None:
        return None, ""
    if cfg.replay == "auto":
        path = config.FIXTURE_DIR / "weather_hourly_dlg_2024.csv"
        if not path.exists() or cfg.site_id != "dlg-bernburg":
            return None, ""
    else:
        path = Path(cfg.replay)
    offset = cfg.replay_utc_offset if cfg.replay_utc_offset is not None else fixture_utc_offset(path)
    return load_hourly_csv(path, site.timezone, offset), path.name


def _make_receiver(cfg: SimulationConfig) -> Transport:
    if cfg.receiver is not None:
        return cfg.receiver
    if cfg.api:
        try:
            httpx.get(cfg.api.rstrip("/") + "/api/v1/health", timeout=3.0).raise_for_status()
        except Exception as exc:
            raise ConnectionError(f"AgroDuet API not reachable at {cfg.api} ({exc}); start it or "
                                  "omit --api to use the in-memory receiver") from exc
        return HttpTransport(cfg.api, gzip=cfg.gzip)
    if cfg.ioto:
        from ..data.ioto import IoTOAdapter

        adapter = IoTOAdapter()               # project/keys/collection from NOSTRADAMUS_IOTO_* env
        adapter.check_config("write")         # fail fast, before any data is generated
        return IoTOTransport(adapter)
    if cfg.mqtt:
        host, _, port = cfg.mqtt.partition(":")
        default_port = 8883 if cfg.mqtt_tls else config.MQTT_PORT
        return MqttTransport(host, int(port or default_port), tls=True if cfg.mqtt_tls else None,
                             ca_certs=cfg.mqtt_ca)
    return MemoryTransport()


def run_simulation(cfg: SimulationConfig) -> dict[str, Any]:
    """Run one scenario and return a JSON-serialisable report (see README of the edge tier)."""
    site = config.SITES[cfg.site_id]
    hourly, replay_name = _resolve_replay(cfg, site)
    kwargs = dict(interval_minutes=cfg.interval_minutes, seed=cfg.seed, device_id=cfg.device_id,
                  channels=cfg.channels)
    try:
        stream = SensorStream(site, cfg.start, cfg.hours, replay=hourly, replay_name=replay_name, **kwargs)
    except ValueError:
        if cfg.replay != "auto":
            raise
        stream = SensorStream(site, cfg.start, cfg.hours, **kwargs)   # auto: window not in fixture
    tmpdir = None
    db_path = cfg.db_path
    if db_path is None:
        tmpdir = tempfile.mkdtemp(prefix="agroduet-edge-")
        db_path = str(Path(tmpdir) / f"{cfg.device_id}.sqlite")
    clock = SimClock(cfg.start)
    receiver = _make_receiver(cfg)
    recorder = MemoryTransport(forward_to=receiver)
    outages = [(cfg.start + timedelta(hours=a), cfg.start + timedelta(hours=b)) for a, b in cfg.outages_h]
    uplink = FlakyTransport(recorder, outages=outages, failure_rate=cfg.failure_rate,
                            ack_loss_rate=cfg.ack_loss_rate, seed=cfg.seed, clock=clock)
    devices = [cfg.device_id] + ([stream.lwc_device_id] if stream.lwc_device_id else [])

    def open_nodes() -> tuple[RingBuffer, dict[str, EdgeNode]]:
        buf = RingBuffer(db_path, capacity=cfg.capacity)
        nodes = {dev: EdgeNode(dev, buf, uplink, site.lat, site.lon, crop=cfg.crop,
                               batch_size=cfg.batch_size, clock=clock, seed=cfg.seed)
                 for dev in devices}
        return buf, nodes

    buffer, nodes = open_nodes()
    primary = nodes[cfg.device_id]
    alerts: list[EdgeAlert] = []
    ingest_s = sync_s = 0.0
    generated = 0
    max_pending, max_pending_at = 0, 0.0
    pending_by_hour: list[int] = []
    restart_info: dict[str, Any] | None = None
    sync_failures = 0
    wall0 = time.perf_counter()
    try:
        for ts, readings in stream:
            clock.now = ts
            t0 = time.perf_counter()
            for r in readings:
                alerts += nodes[r.device_id].ingest(r.variable, r.value, r.unit, ts)
            ingest_s += time.perf_counter() - t0
            generated += len(readings)
            elapsed_h = (ts - cfg.start).total_seconds() / 3600.0
            if cfg.restart_at_h is not None and restart_info is None and elapsed_h >= cfg.restart_at_h:
                before = {dev: n.seq for dev, n in nodes.items()}
                pending_before = len(buffer)
                buffer.close()               # "process exit": all in-memory state is discarded
                del nodes, primary
                buffer, nodes = open_nodes()  # "process start": everything reloaded from SQLite
                primary = nodes[cfg.device_id]
                restart_info = {"at_h": round(elapsed_h, 2), "seq_before": before,
                                "seq_after_reopen": {dev: n.seq for dev, n in nodes.items()},
                                "pending_before": pending_before, "pending_after_reopen": len(buffer)}
            t1 = time.perf_counter()
            res = primary.sync()
            sync_s += time.perf_counter() - t1
            sync_failures += 1 if res["error"] and not res["skipped"] else 0
            if res["pending"] > max_pending:
                max_pending, max_pending_at = res["pending"], elapsed_h
            if ts.minute == 0:
                pending_by_hour.append(res["pending"])
        for node in nodes.values():
            alerts += node.flush_rules()
        # drain: keep syncing (advancing the simulated clock past the backoff) until empty
        drain_rounds = 0
        consecutive_failures = 0
        while len(buffer) and drain_rounds < 200 and consecutive_failures < 8:
            drain_rounds += 1
            res = primary.sync()
            if res["skipped"] or res["error"]:
                consecutive_failures += 0 if res["skipped"] else 1
                clock.advance(max(1.0, res["retry_in_s"] or 1.0))
            else:
                consecutive_failures = 0
        wall_s = time.perf_counter() - wall0
        stats = buffer.stats()
        final_seq = {dev: n.seq for dev, n in nodes.items()}
        still_pending = {(ev.device_id, ev.seq) for ev in buffer.peek_batch(max(1, len(buffer)))}
    finally:
        buffer.close()
        close = getattr(receiver, "close", None)
        if callable(close) and cfg.receiver is None:
            close()
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)

    # ---- integrity audit (from the receiver's confirmed deliveries)
    received = list(recorder.events.values())
    by_pair = Counter((ev.device_id, ev.seq) for ev in received)
    expected = {(dev, s) for dev, last in final_seq.items() for s in range(1, last + 1)}
    lost = len(expected - set(by_pair) - still_pending)   # neither delivered nor still buffered
    duplicated = sum(c - 1 for c in by_pair.values() if c > 1)
    seq_ok = all(sorted(s for d, s in by_pair if d == dev) == list(range(1, final_seq[dev] + 1))
                 for dev in final_seq)
    report: dict[str, Any] = {
        "scenario": {
            "site": cfg.site_id, "start": cfg.start.isoformat(), "hours": cfg.hours,
            "interval_minutes": cfg.interval_minutes, "outages_h": [list(w) for w in cfg.outages_h],
            "restart_at_h": cfg.restart_at_h, "failure_rate": cfg.failure_rate,
            "ack_loss_rate": cfg.ack_loss_rate, "seed": cfg.seed,
            "uplink": describe_transport(receiver), "batch_size": cfg.batch_size,
        },
        "data": {"records": len(stream), "channels": stream.channels, "devices": devices,
                 "provenance": stream.provenance},
        "integrity": {
            "generated": generated, "received_unique": len(received), "lost": lost,
            "duplicated_after_dedup": duplicated, "redeliveries": recorder.duplicates,
            "pending_after_drain": stats["pending"], "dropped_by_capacity": stats["dropped"],
            "seq_contiguous": seq_ok, "buffer_counters": stats,
        },
        "outage": {"max_pending": max_pending, "max_pending_at_h": round(max_pending_at, 2),
                   "failed_sync_attempts": sync_failures, "uplink_counters": dict(uplink.counts),
                   "pending_by_hour": pending_by_hour},
        "throughput": {
            "wall_s": round(wall_s, 3),
            "ingest_events_per_s": round(generated / ingest_s, 1) if ingest_s else None,
            "sync_events_per_s": round(len(received) / sync_s, 1) if sync_s and received else None,
            "note": "single process, this machine; ingest = normalise + rules + SQLite WAL commit "
                    "per event; sync = peek + transport + ack",
        },
        "alerts": {"count": len(alerts), "by_kind": dict(Counter(f"{a.kind}:{a.target or '-'}:{a.level}"
                                                               for a in alerts)),
                   "ids": [a.alert_id for a in alerts],
                   "first": [a.model_dump(mode="json") for a in alerts[:10]]},
        "payload_bytes_per_device_day": payload_sizes(received, cfg.batch_size),
        "restart": restart_info,
        "server_counts": ({"accepted": receiver.stats["accepted"], "duplicates": receiver.stats["duplicates"]}
                          if isinstance(receiver, HttpTransport) else None),
        "config": {f.name: getattr(cfg, f.name) for f in fields(cfg) if f.name != "receiver"},
    }
    return report
