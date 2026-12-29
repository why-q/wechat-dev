from __future__ import annotations

from pathlib import Path
from pathlib import Path
from .dashboard_page_support import _load_stylesheet

RAG_DOCS_EXTRA_CSS: str = _load_stylesheet((
    Path(__file__).parent / "assets" / "dashboard_styles" / "rag-docs-library.css",
    Path(__file__).parent / "assets" / "dashboard_styles" / "rag-docs-panels.css",
)).decode("utf-8")
