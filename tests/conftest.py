"""Hace importable `tools/export_uhk_config.py` desde los tests."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
