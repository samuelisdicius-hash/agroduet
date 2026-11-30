<!-- SPDX-License-Identifier: Apache-2.0 -->
# Deploying AgroDuet (v0.1.0)

AgroDuet v0.1.0 is a lab prototype. The only deployment that was run and tested is a **local installation on
Windows 11 with CPython 3.14.3** (API and PWA served by uvicorn on localhost; edge node as a simulator
process). Everything else in this document is a prepared configuration or a plan, and is labelled as such.

## 1. What is deployed

| Part | Process | State it keeps | v0.1 status |
|---|---|---|---|
| API + PWA (Tiers B and C) | `uvicorn agroduet.api.main:app` (one worker); the PWA is served as static files at `/` | SQLite store (`AGRODUET_DB_PATH`), download cache (`AGRODUET_CACHE_DIR`) | Run locally (T1, T3, T4) |
| Edge node (Tier A) | `python -m agroduet.edge.node` | SQLite ring buffer (`--db`) | **Simulator only:** v0.1 has no driver for real sensors; the CLI simulates or replays readings through the real edge code (T2) |
| NOSTRADAMUS services | STAC catalogues, IoT Observatory, M1/M4 files, Data Cube | - | STAC used live; others need onboarding credentials |

## 2. NOSTRADAMUS execution options A-C

Annex 1.1 (Section 3.3.2, Table 4) asks applications to stay portable across three execution options. The
final environment is communicated in Sprint 1.

| Option | Description (Annex 1.1) | How AgroDuet would run | v0.1 status |
|---|---|---|---|
| **A. DataHub workspaces** (reference) | Managed JupyterHub spawning containerised JupyterLab / VS Code / QGIS with toolboxes, persistent workspace, container registry, CWL execution | Tier B code in the workspace based on the Cube-in-a-Box image: `DatacubeEOBackend` reads Sentinel-2 with `dc.load`; IoT Observatory through the official SDK with keys from the workspace environment; risk cards computed in notebooks or batch scripts; the API started inside the workspace for integration tests | Planned (Sprint 1); no access yet |
| **B. Pre-configured VM / OCI images** | Versioned VM or OCI images that reproduce the DataHub toolchain for offline or local execution (hash and date in the onboarding pack) | The same code and tests inside the provided image, pinned by digest; AgroDuet's runtime requirements added on top | Planned (Sprint 1) |
| **C. Applicant-side containerised execution** | The applicant runs OCI/CWL-compliant containers locally or in its own cloud and uses only public NOSTRADAMUS APIs; base image and package lockfile listed | The `Dockerfile` in the repository (API + PWA); talks to NOSTRADAMUS only through the STAC catalogues, the IoT Observatory API and M1/M4 files | **Dockerfile written, image not built** (no container runtime on the development machine); package versions pinned by `constraints.txt` (pip freeze of the tested environment) and the IoTO SDK by commit; base image pinned by digest (looked up on 2026-11-30) |

Portability measures already in v0.1: all endpoints and keys are environment variables (see the
configuration table in `README.md`); no secrets in the code; the Earth-observation access has two
interchangeable backends (STAC/COG and `datacube`); the API and the edge node have no platform-specific
dependencies.

## 3. Local installation (tested)

See the quick start in `README.md`. In short, from the repository root:

```powershell
py -3 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m pytest -q
.venv\Scripts\python.exe -m uvicorn agroduet.api.main:app --port 8000
```

`requirements.txt` contains the runtime packages first and then, below the `# Test` line, test- and
validation-only packages (pytest, playwright, matplotlib, ...). Its `>=` bounds are minimum versions that were
not tested at these bounds. `constraints.txt` holds the exact versions of the environment the tests ran in
(pip freeze, CPython 3.14.3, Windows 11); for a reproducible installation use
`python -m pip install -r requirements.txt -c constraints.txt`. One runtime package, `nostradamus-ioto-sdk`, is
installed from its GitHub repository at the tested commit `068b4270c23b70ca06bc3d57538a12d353195d3a` and needs
`git` (pip does not accept VCS links in a constraints file, so the pin is in `requirements.txt`).

## 4. Container image (option C)

### Build and run

```bash
docker build -t agroduet-api:0.1.0 .
docker run --rm -p 127.0.0.1:8000:8000 -v agroduet-data:/data -e AGRODUET_EDGE_TOKEN=<token> agroduet-api:0.1.0
# without network access (replay dates covered by the committed fixtures only):
docker run --rm -p 127.0.0.1:8000:8000 -e AGRODUET_OFFLINE=1 agroduet-api:0.1.0
```

`-p 127.0.0.1:8000:8000` publishes the port on the host's loopback interface only (a plain `-p 8000:8000`
binds all host interfaces). Then open http://127.0.0.1:8000/. Service workers need `localhost` or HTTPS;
behind any other host name put the container behind a TLS-terminating reverse proxy.

### What the image contains

* Base `python:3.14-slim` (the Python minor version the tests ran on), pinned by the digest that Docker Hub's
  public API returned for that tag on 2026-11-30 (then also tagged `3.14.10-slim`, Debian trixie; see the
  comment in the `Dockerfile`); a build stage installs the runtime part of
  `requirements.txt` (the lines above `# Test`) with `-c constraints.txt` into `/opt/venv`; `git` is used only
  in the build stage.
* `agroduet/`, `pwa/` (without its tests and tools, see `.dockerignore`), `tests/fixtures/` (offline fallback
  for replay dates), `LICENSE`, `NOTICE`.
* Runs as the non-root user `agroduet` (uid 10001). The only writable path is the volume `/data`
  (`AGRODUET_CACHE_DIR=/data/cache`, `AGRODUET_DB_PATH=/data/agroduet.db`).
* Health check: `GET /api/v1/health` every 30 s with Python's `urllib` (the slim image has no curl).
* One uvicorn worker, because the risk-card cache and the lock around the edge rule state live in the process.

### What was checked, and what was not

* **Checked on 2026-11-30 (static checks only, made for the earlier `python:3.12-slim` base):** all Python
  files of `agroduet/` parse with the Python 3.12 grammar (`ast.parse(..., feature_version=(3, 12))`), and
  every module except the package `__init__` files uses `from __future__ import annotations`. A
  `pip install --dry-run` of the runtime requirements (without the git-sourced IoT Observatory SDK) for
  CPython 3.12 on manylinux x86_64 found binary wheels for every resolved package; environment markers were
  evaluated on the Windows host, so Linux-only extras such as `uvloop` were not part of that resolution. The
  IoT Observatory SDK declares `Requires-Python >= 3.10`. On the development machine
  `pip install --dry-run -r requirements.txt -c constraints.txt` (without the SDK line) resolved without
  conflicts.
* **Not checked:** building the image (now `python:3.14-slim` with `constraints.txt`), whether every pinned
  version has a Linux wheel, starting the image, the health check, and running the test suite in the
  container. These are the first tasks of Sprint 1.

### Before using the image outside a lab

* Build and test the image (the base image is pinned by digest since 2026-11-30, but the image was never built)
  and regenerate `constraints.txt` from the tested container build.
* Authentication: `POST /api/v1/edge/*` and `GET /api/v1/observations` (positions, free text) require
  `Authorization: Bearer <AGRODUET_EDGE_TOKEN>`; without a configured token they are **closed** (HTTP 403)
  unless `AGRODUET_EDGE_AUTH=off` is set for local lab use. `POST /api/v1/observations` (the PWA outbox) and
  the other GET endpoints stay open: the PWA cannot keep a secret. They are bounded instead: input models with
  length / range limits, a 16 MB body limit for every request, and an in-memory rate limit per client for
  `POST /api/v1/observations` and `GET /api/v1/eo/scenes` (`AGRODUET_RATE_LIMIT_PER_MIN`, default 60). Scene
  searches are rounded to whole months and the STAC disk cache is capped (`AGRODUET_STAC_CACHE_MAX_FILES`,
  default 10,000; `AGRODUET_STAC_CACHE_MAX_MB`, default 1,024). This is not enough for the open internet: do
  not expose the API there; put it behind a TLS reverse proxy with real user authentication first.
* The API serves only the PWA's app shell and sets `X-Content-Type-Options`, `Referrer-Policy`,
  `X-Frame-Options` and CSP `frame-ancestors 'none'`. `/docs` loads a pinned Swagger UI (5.17.14, Subresource
  Integrity) from cdn.jsdelivr.net; `AGRODUET_API_DOCS=off` disables it (`/openapi.json` stays).
* Back up `/data/agroduet.db`; v0.1 has no data-retention policy for observations, which may contain
  positions and free text.
* The open items of the validation report apply (Section 8). D1 (offline start of the PWA when served by the
  API) failed in the validation run before the defect fixes and works since the fix (T4): CORS applies to
  `/api/*` only (so `/openapi.json` has no CORS headers either) and the service worker ignores `Vary` for
  the app shell; static files are sent gzip-compressed with `Cache-Control` (D7).

## 5. Notes for Cube-in-a-Box and the NOSTRADAMUS JupyterHub

Annex 1.1 (Section 3.6) requires applications that use Data Cube data to run in Python 3 inside the
Cube-in-a-Box environment (`ghcr.io/livingearthlab/cube-in-a-box`) and to use the Open Data Cube API
(`datacube.Datacube`, `dc.load`). Additional dependencies go into `requirements.txt` and must not conflict with
the base image. Plan for Sprint 1:

1. Open a workspace with the Cube-in-a-Box image and install AgroDuet's runtime requirements on top; run
   `pip check`. AgroDuet's minimum versions (for example `numpy>=2.3`, `pandas>=2.2`, `xarray>=2025.1`,
   `rasterio>=1.4`) were chosen on the development machine and may be relaxed if the tests pass with the
   versions of the image.
2. Run the offline test suite (`AGRODUET_OFFLINE=1 python -m pytest -q`) inside the image.
3. Read NDVI through the Data Cube:

   ```python
   from datetime import date
   from agroduet import config
   from agroduet.data.eo_backends import DatacubeEOBackend

   backend = DatacubeEOBackend()          # datacube.Datacube(app="agroduet"), product "s2_l2a"
   field = config.FIELDS["dlg-ww-01"]
   ndvi = backend.ndvi_timeseries(field.geometry, date(2024, 3, 1), date(2024, 7, 31), max_cloud=40)
   ```

   `DatacubeEOBackend` has not yet run against a real index. Check the product name, the measurement names
   (`B04`, `B08`, `SCL`), the asset signing (`patch_url`) and the footprint handling, and compare the result
   with `StacEOBackend` on the same scenes.
4. Keep IoT Observatory keys in the workspace environment (`NOSTRADAMUS_IOTO_*`), never in notebooks.
5. Check whether the workspace can reach the Open-Meteo API. If not, run with a pre-filled cache
   (`AGRODUET_CACHE_DIR`) or use IoT Observatory and Data Cube weather data instead.
6. Batch runs (option A or B) use the same image; CWL packaging of the field-NDVI step is planned for
   Sprint 3 (REQ-EO-05).

## 6. Edge node (Tier A) - planned field deployment

Not deployed in v0.1. Notes for Sprints 2-3:

* **Sensor input is missing.** v0.1 offers `--simulate` and `--status` only. A reader for the real station
  (for example the DLG station or a sensor logger on the node) has to be written and must call
  `EdgeNode.ingest(variable, value, unit, ts)`.
* **Hardware:** the energy budget and hardware choice are a Sprint 2 task. v0.1 numbers come from a laptop
  (T6 after the fix of defect D6: 0.117 ms CPU per reading and 50 MiB memory after 3,456 readings, with
  neither pandas nor numpy loaded; 97 MiB before the fix, when the shared rule module loaded pandas).
* **Durability:** keep the buffer file on persistent storage. With the default `synchronous=NORMAL`, SQLite
  may lose the last transactions after a power cut (no corruption); `RingBuffer(path, synchronous="FULL")`
  trades write speed for durability and was not benchmarked.
* **Time:** event timestamps come from the system clock; a node without a real-time clock needs NTP before it
  records data.
* **Uplink:** HTTP with gzip to the AgroDuet API (`--api`, token in `AGRODUET_EDGE_TOKEN`), MQTT to a broker
  (`--mqtt`, credentials in `AGRODUET_MQTT_USERNAME` / `AGRODUET_MQTT_PASSWORD`), or the IoT Observatory
  (`--ioto`, `NOSTRADAMUS_IOTO_*`). Delivery is at least once; receivers de-duplicate by `event_id`.
* **TLS for edge credentials:** the node refuses to send the API token over plain `http://` or MQTT
  credentials without TLS to any host other than localhost. Use an `https://` API URL, and for MQTT
  `--mqtt-tls` (or `AGRODUET_MQTT_TLS=1`; default port 8883) with `--mqtt-ca <file>` (or `AGRODUET_MQTT_CA`) for
  a private broker CA. `AGRODUET_ALLOW_INSECURE_CREDENTIALS=1` is an explicit override for closed lab networks.
* **Service:** run under a process supervisor (for example a systemd unit with automatic restart); the buffer
  and the sequence numbers survive restarts (T2).
