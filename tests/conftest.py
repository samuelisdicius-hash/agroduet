# SPDX-License-Identifier: Apache-2.0
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def pytest_collection_modifyitems(config, items):
    if os.getenv("AGRODUET_OFFLINE", "0") == "1":
        skip = pytest.mark.skip(reason="offline mode")
        for item in items:
            if "network" in item.keywords:
                item.add_marker(skip)
