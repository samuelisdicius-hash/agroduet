# SPDX-License-Identifier: Apache-2.0
"""Shared helpers of the technical (software) lab-validation scripts ``validation/tech/t*.py``.

* paths (``ROOT`` = ``prototype/``, results go to ``validation/results/tech_*``),
* a description of the machine the measurements were taken on (every number in the result files is
  a measurement on THIS machine, not on Raspberry-Pi-class hardware),
* :class:`ApiServer`: the real AgroDuet API (``agroduet.api.main:app``) started with uvicorn in a child
  process on a free localhost port with its own temporary SQLite database,
* small statistics helpers (percentiles as in ``numpy.percentile``, linear interpolation).

Nothing in this module produces a result by itself; it only measures and records.
"""
from __future__ import annotations

import atexit
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

# numpy is imported inside percentiles() only: T6 runs its edge-node child process from t6_footprint.py, which
# imports this module, and that child must load only what the edge code loads (a top-level numpy import here
# made T6 report numpy as loaded by the edge process; corrected 2026-11-30 after the fix of defect D6).

ROOT = Path(__file__).resolve().parents[2]          # prototype/
TECH_DIR = ROOT / "validation" / "tech"
RESULTS_DIR = ROOT / "validation" / "results"
PY = sys.executable                                  # the venv interpreter that runs the script

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def now_iso() -> str:
    """Current UTC time, second precision, ISO 8601."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def rel(path: Path | str) -> str:
    """Path relative to ``prototype/`` with forward slashes (for result files)."""
    p = Path(path).resolve()
    try:
        return p.relative_to(ROOT).as_posix()
    except ValueError:
        return p.as_posix()


def write_json(path: Path, obj: Any) -> Path:
    """Write pretty JSON (UTF-8, trailing newline); returns the path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    return path


def pkg_versions(names: Iterable[str]) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    for name in names:
        try:
            out[name] = version(name)
        except PackageNotFoundError:
            out[name] = None
    return out


def _cpu_name() -> str:
    """CPU model string (Windows registry, /proc/cpuinfo or platform.processor())."""
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
                return str(winreg.QueryValueEx(key, "ProcessorNameString")[0]).strip()
        except OSError:
            pass
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.lower().startswith(("model name", "hardware", "model")):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or "unknown"


def machine_info() -> dict[str, Any]:
    """Hardware/software context of the measurements (recorded in every result file)."""
    info: dict[str, Any] = {
        "note": "All timings, rates and memory figures were measured on this machine (x86-64 laptop), "
                "NOT on Raspberry-Pi-class edge hardware.",
        "os": f"{platform.system()} {platform.release()} ({platform.version()})",
        "machine": platform.machine(),
        "cpu": _cpu_name(),
        "logical_cpus": os.cpu_count(),
        "python": platform.python_version(),
        "python_impl": platform.python_implementation(),
    }
    try:
        import psutil

        info["ram_bytes"] = int(psutil.virtual_memory().total)
        info["physical_cores"] = psutil.cpu_count(logical=False)
        # context for timing results: other work on the machine at the start of the measurement
        info["system_cpu_load_percent_1s_at_start"] = psutil.cpu_percent(interval=1.0)
        info["python_processes_running_at_start"] = sum(
            1 for p in psutil.process_iter(["name"]) if (p.info.get("name") or "").lower().startswith("python"))
    except Exception:  # noqa: BLE001 - optional detail
        pass
    return info


def free_port() -> int:
    """A currently free TCP port on 127.0.0.1."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def port_is_free(port: int) -> bool:
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def percentiles(values: Sequence[float], ps: Sequence[float] = (50, 90, 95, 99)) -> dict[str, float | None]:
    """``{"p50": .., ...}`` with numpy's default linear interpolation plus min/max/mean/n."""
    import numpy as np   # lazy: see the note at the top of this module

    arr = np.asarray([v for v in values if v is not None], dtype=float)
    if arr.size == 0:
        return {"n": 0}
    out: dict[str, float | None] = {"n": int(arr.size), "min": float(arr.min()), "mean": float(arr.mean())}
    for p in ps:
        out[f"p{int(p) if float(p).is_integer() else p}"] = float(np.percentile(arr, p))
    out["max"] = float(arr.max())
    return out


def rounded(obj: Any, nd: int = 3) -> Any:
    """Round floats recursively (for compact JSON)."""
    if isinstance(obj, float):
        return round(obj, nd)
    if isinstance(obj, Mapping):
        return {k: rounded(v, nd) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [rounded(v, nd) for v in obj]
    return obj


class ApiServer:
    """The real AgroDuet API (``agroduet.api.main:app``) in a uvicorn child process.

    Args:
        port: TCP port on 127.0.0.1 (default: a free one).
        db_path: SQLite file of the API store (default: a new temporary directory).
        env: extra environment variables (e.g. ``AGRODUET_OFFLINE=1``).
        log_path: where uvicorn's stdout/stderr go (default: next to the database).
        workers: uvicorn worker processes (default 1, the documented way of running the prototype).
        app, app_dir: uvicorn application spec and ``--app-dir`` (default: the unchanged product app).
    """

    def __init__(self, port: int | None = None, db_path: Path | None = None,
                 env: Mapping[str, str] | None = None, log_path: Path | None = None, workers: int = 1,
                 app: str = "agroduet.api.main:app", app_dir: Path | None = None) -> None:
        self.port = port or free_port()
        self.tmpdir = Path(tempfile.mkdtemp(prefix="agroduet-tech-api-"))
        atexit.register(self._cleanup)   # stop the server and delete the temporary folder at interpreter exit
        self.db_path = Path(db_path) if db_path else self.tmpdir / "api.db"
        self.log_path = Path(log_path) if log_path else self.tmpdir / "uvicorn.log"
        self.extra_env = dict(env or {})
        self.workers = workers
        self.app = app
        self.app_dir = app_dir
        self.proc: subprocess.Popen[bytes] | None = None
        self.started_s: float | None = None
        self.starts: list[dict[str, Any]] = []

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self, timeout_s: float = 120.0) -> float:
        """Start uvicorn and wait for ``/api/v1/health``; returns seconds from spawn to first 200."""
        import httpx

        if self.proc is not None and self.proc.poll() is None:
            raise RuntimeError("server already running")
        env = dict(os.environ)
        env.update({"AGRODUET_DB_PATH": str(self.db_path), "PYTHONUNBUFFERED": "1"})
        # Lab runs on localhost: the edge endpoints are closed without a token since the review fixes
        # of 2026-11-30; the validation scripts open them explicitly (pass AGRODUET_EDGE_TOKEN to test auth).
        if not env.get("AGRODUET_EDGE_TOKEN"):
            env.setdefault("AGRODUET_EDGE_AUTH", "off")
        env.update(self.extra_env)
        cmd = [PY, "-m", "uvicorn", self.app, "--host", "127.0.0.1", "--port", str(self.port),
               "--log-level", "warning"]
        if self.app_dir is not None:
            cmd += ["--app-dir", str(self.app_dir)]
            env["PYTHONPATH"] = os.pathsep.join([str(ROOT), env.get("PYTHONPATH", "")]).rstrip(os.pathsep)
        if self.workers > 1:
            cmd += ["--workers", str(self.workers)]
        self._log = open(self.log_path, "ab")  # noqa: SIM115 - closed in stop()
        t0 = time.perf_counter()
        self.proc = subprocess.Popen(cmd, cwd=str(ROOT), env=env, stdout=self._log, stderr=subprocess.STDOUT)
        deadline = t0 + timeout_s
        with httpx.Client(timeout=2.0) as client:
            while time.perf_counter() < deadline:
                if self.proc.poll() is not None:
                    raise RuntimeError(f"uvicorn exited with {self.proc.returncode}; see {self.log_path}")
                try:
                    if client.get(self.base + "/api/v1/health").status_code == 200:
                        self.started_s = time.perf_counter() - t0
                        self.starts.append({"at": now_iso(), "spawn_to_health_s": self.started_s})
                        return self.started_s
                except httpx.HTTPError:
                    pass
                time.sleep(0.05)
        self.stop()
        raise TimeoutError(f"API did not become healthy within {timeout_s} s")

    def stop(self) -> None:
        """Terminate the server process (TerminateProcess on Windows, SIGTERM elsewhere) and wait until it is gone.

        On Windows the venv ``python.exe`` is a launcher that runs the real interpreter as a child process
        (killed through the launcher's job object); that child is waited for as well, so the port and the
        log file are released when this method returns.
        """
        if self.proc is not None:
            children = []
            try:
                import psutil

                children = psutil.Process(self.proc.pid).children(recursive=True)
            except Exception:  # noqa: BLE001 - psutil missing or process already gone
                pass
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=20)
            if children:
                import psutil

                _, alive = psutil.wait_procs(children, timeout=10)
                for p in alive:
                    p.kill()
                psutil.wait_procs(alive, timeout=10)
            self.proc = None
        log = getattr(self, "_log", None)
        if log is not None and not log.closed:
            log.close()

    def _cleanup(self) -> None:
        try:
            self.stop()
        finally:
            shutil.rmtree(self.tmpdir, ignore_errors=True)

    def log_tail(self, n: int = 40) -> list[str]:
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
        except OSError:
            return []

    def __enter__(self) -> "ApiServer":
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()
