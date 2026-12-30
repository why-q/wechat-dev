from __future__ import annotations

from pathlib import Path
from .dashboard_assets import _load_stylesheet

LEARNED_EXTRA_CSS: str = _load_stylesheet(Path(__file__).parent / "styles" / "learned-extra.css").decode("utf-8")
