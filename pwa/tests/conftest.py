# SPDX-License-Identifier: Apache-2.0
"""Fixtures for the PWA tests (run from prototype/: ``.venv/Scripts/python.exe -m pytest pwa/tests``).

Browser tests drive the INSTALLED Google Chrome (``channel="chrome"``) or, as fallback, Microsoft
Edge (``channel="msedge"``) through the Python Playwright package; no Playwright browser download
is needed. They are skipped when neither browser can be launched.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

PWA_DIR = Path(__file__).resolve().parent.parent
ROOT_DIR = PWA_DIR.parent
for p in (ROOT_DIR, PWA_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

SCREENSHOT_DIR = ROOT_DIR / "validation" / "results" / "screenshots"


def pytest_collection_modifyitems(config, items):
    """Same rule as tests/conftest.py: AGRODUET_OFFLINE=1 skips tests marked `network`."""
    if os.getenv("AGRODUET_OFFLINE", "0") == "1":
        skip = pytest.mark.skip(reason="offline mode (AGRODUET_OFFLINE=1)")
        for item in items:
            if "network" in item.keywords:
                item.add_marker(skip)


@pytest.fixture(scope="session")
def browser():
    """A headless Chromium-family browser from the local installation (Chrome, else Edge)."""
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as pw:
        errors = []
        launched = None
        for channel in ("chrome", "msedge"):
            try:
                launched = pw.chromium.launch(channel=channel, headless=True)
                break
            except Exception as exc:  # browser not installed / not launchable
                errors.append(f"{channel}: {exc}")
        if launched is None:
            pytest.skip("no installed Chrome or Edge could be launched: " + " | ".join(errors))
        yield launched
        launched.close()


@pytest.fixture()
def server():
    """PWA dev server (static files + mock API) on a free localhost port."""
    import dev_server

    srv = dev_server.start_in_thread()
    yield srv
    try:
        dev_server.stop(srv)
    except Exception:
        pass


@pytest.fixture(scope="session")
def screenshot_dir(tmp_path_factory) -> Path:
    """Folder for test screenshots: a temporary folder by default, so a test run never rewrites the
    committed evidence; ``AGRODUET_WRITE_EVIDENCE=1`` writes to validation/results/screenshots instead
    (used deliberately to regenerate the evidence images)."""
    if os.getenv("AGRODUET_WRITE_EVIDENCE", "0") == "1":
        SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
        return SCREENSHOT_DIR
    return tmp_path_factory.mktemp("screenshots")
