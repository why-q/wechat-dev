from __future__ import annotations

from pathlib import Path
from .dashboard_assets import _load_stylesheet

FLOW_EXTRA_CSS: str = _load_stylesheet(Path(__file__).parent / "styles" / "flow-extra.css").decode("utf-8")
