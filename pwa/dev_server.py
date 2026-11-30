# SPDX-License-Identifier: Apache-2.0
"""Development / test server for the AgroDuet PWA (standard library ``http.server``).

* Serves the static PWA from ``pwa/`` with explicit MIME types (Windows registries sometimes map
  ``.js`` to ``text/plain``, which breaks ES modules) and ``Cache-Control: no-cache``. Static files
  are sent with ``Vary: Origin`` (as CORS-enabled servers and CDNs do, and as the AgroDuet API did
  before the fix of defect D1), so the offline browser tests exercise the service worker's handling
  of ``Vary`` (Chrome sends ``Origin`` with module-script requests, not with the precache requests).
* Emulates the read endpoints of the REST contract from the illustrative files in ``pwa/mock/``
  (``/api/v1/health``, ``/sites``, ``/fields``, ``/fields/{id}/riskcard`` - without ``date`` the
  newest mock date stands in for "today"); such responses carry
  ``X-AgroDuet-Data: mock`` so the PWA shows its "mock data" banner.
* Implements ``POST /api/v1/observations`` in memory: the body is validated with the shared
  contract model ``agroduet.models.Observation`` and stored idempotently on ``client_id``
  (response ``{"stored": true, "duplicate": <bool>}``), like the real API.

This is NOT the production API (that is FastAPI in ``agroduet/api``, owned by B5). Use it for UI
work without the backend and for the Playwright tests in ``pwa/tests``.

Usage (from prototype/):  .venv/Scripts/python.exe pwa/dev_server.py --port 8765
then open http://127.0.0.1:8765/?mock=1  (static mock files) or http://127.0.0.1:8765/ (emulated API).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

PWA_DIR = Path(__file__).resolve().parent
ROOT_DIR = PWA_DIR.parent
MOCK_DIR = PWA_DIR / "mock"
MAX_BODY_BYTES = 64 * 1024

try:  # validate observations against the shared contract when the package is importable
    if str(ROOT_DIR) not in sys.path:
        sys.path.insert(0, str(ROOT_DIR))
    from agroduet.models import Observation  # noqa: E402
except Exception:  # pragma: no cover - the PWA can be developed without the Python package
    Observation = None  # type: ignore[assignment]


ENGINE_I18N_DIR = ROOT_DIR / "agroduet" / "i18n"
ENGINE_LANGS = ("en", "de", "lt", "el")


def engine_catalog(lang: str) -> dict[str, Any]:
    """Like GET /api/v1/i18n/{lang} of the real API: the engine's label catalogue (files in
    agroduet/i18n/, owned by the engine) with English merged in; empty if the files are absent."""
    code = lang.lower().replace("_", "-").split("-")[0]
    code = code if code in ENGINE_LANGS else "en"
    messages: dict[str, str] = {}
    for name in dict.fromkeys(("en", code)):
        path = ENGINE_I18N_DIR / f"{name}.json"
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            messages.update({str(k): str(v) for k, v in data.items() if not str(k).startswith("_")})
    return {"lang": code, "supported": list(ENGINE_LANGS), "messages": messages}


class ObservationStore:
    """Thread-safe in-memory store, idempotent on ``client_id``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.items: dict[str, dict[str, Any]] = {}
        self.post_count = 0

    def add(self, obs: dict[str, Any]) -> bool:
        """Store an observation; return True if it was a duplicate (already stored)."""
        with self._lock:
            self.post_count += 1
            duplicate = obs["client_id"] in self.items
            if not duplicate:
                self.items[obs["client_id"]] = obs
            return duplicate


class PwaRequestHandler(SimpleHTTPRequestHandler):
    """Static files + mock API."""

    server: "PwaDevServer"
    extensions_map = {
        **SimpleHTTPRequestHandler.extensions_map,
        ".html": "text/html; charset=utf-8",
        ".js": "text/javascript; charset=utf-8",
        ".mjs": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".webmanifest": "application/manifest+json; charset=utf-8",
        ".svg": "image/svg+xml",
        ".png": "image/png",
        ".md": "text/markdown; charset=utf-8",
    }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, directory=str(PWA_DIR), **kwargs)

    # ------------------------------------------------------------------ helpers
    def end_headers(self) -> None:  # noqa: D401 - http.server API
        """Add development headers to every response (``Vary`` on static files, see the module docstring)."""
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        if getattr(self, "_static_request", False) and self.server.static_vary:
            self.send_header("Vary", self.server.static_vary)
        super().end_headers()

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        """Record every request (used by the tests); print only when not quiet."""
        self.server.record(self.command, self.path, int(code) if str(code).isdigit() else 0)
        if not self.server.quiet:
            super().log_request(code, size)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - http.server API
        if not self.server.quiet:
            super().log_message(format, *args)

    def _json(self, status: int, payload: Any, mock: bool = True) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if mock:
            self.send_header("X-AgroDuet-Data", "mock")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _mock_file(self, path: Path) -> None:
        if not path.is_file():
            self._json(404, {"detail": f"no mock data: {path.name}"})
            return
        self._json(200, json.loads(path.read_text(encoding="utf-8")))

    @staticmethod
    def _mock_today() -> str:
        try:
            return str(json.loads((MOCK_DIR / "index.json").read_text(encoding="utf-8"))["default_date"])
        except (OSError, ValueError, KeyError):
            return ""

    # ------------------------------------------------------------------- routes
    def do_GET(self) -> None:  # noqa: N802 - http.server API
        """Static files, or the emulated read API under /api/v1."""
        parts = urlsplit(self.path)
        self._static_request = not parts.path.startswith("/api/")
        if self._static_request:
            super().do_GET()
            return
        path = parts.path.rstrip("/")
        if self.path in self.server.overrides:            # test hook: simulate changed server data
            self._json(200, self.server.overrides[self.path])
        elif path == "/api/v1/health":
            self._json(200, {"status": "ok", "version": "0.1.0"})
        elif path == "/api/v1/sites":
            self._mock_file(MOCK_DIR / "sites.json")
        elif path == "/api/v1/fields":
            self._mock_file(MOCK_DIR / "fields.json")
        elif m := re.fullmatch(r"/api/v1/fields/([A-Za-z0-9_-]+)/riskcard", path):
            # no date = the live card; like the real API ("today" at the site) the dev server answers
            # with its newest mock date (mock/index.json default_date)
            day = (parse_qs(parts.query).get("date") or [""])[0] or self._mock_today()
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                self._json(422, {"detail": "query parameter 'date' must be YYYY-MM-DD"})
                return
            self._mock_file(MOCK_DIR / "riskcards" / f"{m.group(1)}_{day}.json")
        elif m := re.fullmatch(r"/api/v1/i18n/([A-Za-z_-]{2,16})", path):
            self._json(200, engine_catalog(m.group(1)))
        else:
            self._json(404, {"detail": "Not Found"})

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        """POST /api/v1/observations (idempotent on client_id)."""
        self._static_request = False
        if urlsplit(self.path).path.rstrip("/") != "/api/v1/observations":
            self._json(404, {"detail": "Not Found"})
            return
        if self.server.fail_posts:
            self._json(503, {"detail": "simulated outage"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY_BYTES:
            self._json(413 if length > MAX_BODY_BYTES else 400, {"detail": "invalid body size"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._json(400, {"detail": "body is not JSON"})
            return
        if Observation is not None:
            try:
                payload = Observation.model_validate(payload).model_dump(mode="json")
            except Exception as exc:  # pydantic.ValidationError
                errors = exc.errors() if hasattr(exc, "errors") else str(exc)
                self._json(422, {"detail": json.loads(json.dumps(errors, default=str))})
                return
        elif not isinstance(payload, dict) or not payload.get("client_id"):
            self._json(422, {"detail": "client_id required"})
            return
        duplicate = self.server.store.add(payload)
        self._json(200, {"stored": True, "duplicate": duplicate})


class PwaDevServer(ThreadingHTTPServer):
    """Threaded dev server with a shared observation store and a request log."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], store: ObservationStore | None = None, quiet: bool = True) -> None:
        super().__init__(address, PwaRequestHandler)
        self.store = store or ObservationStore()
        self.quiet = quiet
        self.fail_posts = False
        #: ``Vary`` value sent with static files ("" = none); see the module docstring (defect D1)
        self.static_vary = "Origin"
        #: GET path (incl. query) under /api/ -> JSON payload served instead of the mock file
        self.overrides: dict[str, Any] = {}
        self.request_log: list[tuple[float, str, str, int]] = []
        self._log_lock = threading.Lock()

    def record(self, method: str, path: str, status: int) -> None:
        """Append (time, method, path, status) to the request log."""
        with self._log_lock:
            self.request_log.append((time.time(), method, path, status))

    @property
    def base_url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}/"


def start_in_thread(host: str = "127.0.0.1", port: int = 0, store: ObservationStore | None = None,
                    quiet: bool = True) -> PwaDevServer:
    """Start a server in a daemon thread (port 0 = any free port) and return it."""
    server = PwaDevServer((host, port), store=store, quiet=quiet)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
    return server


def stop(server: PwaDevServer) -> None:
    """Stop a server started with start_in_thread and release its port."""
    server.shutdown()
    server.server_close()


def main(argv: list[str] | None = None) -> None:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description="AgroDuet PWA development server (static + mock API)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    server = PwaDevServer((args.host, args.port), quiet=not args.verbose)
    print(f"AgroDuet PWA dev server: {server.base_url}?mock=1  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
