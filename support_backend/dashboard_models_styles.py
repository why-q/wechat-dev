from __future__ import annotations

from pathlib import Path
from .dashboard_page_support import _load_stylesheet

MODELS_EXTRA_CSS: str = _load_stylesheet(Path(__file__).parent / "assets" / "dashboard_styles" / "models-extra.css").decode("utf-8")
