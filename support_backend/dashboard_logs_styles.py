from __future__ import annotations

from pathlib import Path
from .dashboard_page_support import _load_stylesheet

LOGS_EXTRA_CSS: str = _load_stylesheet(Path(__file__).parent / "assets" / "dashboard_styles" / "logs-extra.css").decode("utf-8")
