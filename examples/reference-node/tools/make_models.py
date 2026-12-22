"""Writes the STEP models of the components: `uv run python tools/make_models.py`."""

import datetime
import sys
from pathlib import Path

from build123d import export_step

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "cad"))

from components import ALL  # noqa: E402

for name, make in ALL.items():
    export_step(make(), ROOT / "models" / f"{name}.step", timestamp=datetime.datetime(2000, 1, 1))
